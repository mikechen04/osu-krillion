"""The game state machine. Everything that matters (timer, locking, matching) happens here, server-side.

Flow for one player on one game day:
  start_next()  -> server creates the Response row and stamps `served_at`; that starts the 25s timer
  submit_answer -> server checks its own clock, snaps the answer to the closest one in the pool
                   (or turns it away), and locks the row. No score is shown: points are worked out
                   after the day ends from what everyone answered (game/settlement.py) and the
                   player watches them revealed on the results page.
A question left unanswered is closed as a timeout the next time anything looks at it.
"""

from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q

from . import clock, pool, scheduling
from .matching import MAX_ANSWER_LEN, compact, match_answer
from .models import AnswerSuggestion, Attempt, Question, Response
from .tiers import MAX_POINTS, tier_info


class GameError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, status, extra


# --- helpers -----------------------------------------------------------------

def todays_questions(day):
    """The day's full set, or None if there aren't enough approved questions to fill it.
    Gaps are filled automatically from the approved queue."""
    n = settings.QUESTIONS_PER_DAY
    scheduling.ensure_day(day, allow_random=True)
    questions = list(Question.objects.filter(date=day, status=Question.Status.APPROVED).order_by("position"))
    if [q.position for q in questions] != list(range(1, n + 1)):
        return None
    return questions


def _deadline(response: Response):
    return response.served_at + timedelta(seconds=settings.QUESTION_SECONDS)


def _close(response: Response, *, answered_at, raw="", normalized="", matched=None, timed_out=False):
    """Lock a response. The `answered_at IS NULL` filter makes this a compare-and-set, so two
    simultaneous submits can never both win. Returns True if this call did the locking."""
    updated = Response.objects.filter(pk=response.pk, answered_at__isnull=True).update(
        answered_at=answered_at,
        raw_answer=raw,
        normalized=normalized,
        matched=matched,
        timed_out=timed_out,
    )
    return updated == 1


def _refresh_attempt(attempt: Attempt):
    agg = attempt.responses.filter(answered_at__isnull=False).aggregate(n=Count("id"))
    fields = {}
    if agg["n"] == settings.QUESTIONS_PER_DAY and attempt.finished_at is None:
        fields["finished_at"] = clock.now()
    if fields:
        Attempt.objects.filter(pk=attempt.pk).update(**fields)


def _settle(attempt: Attempt, at):
    """Close any question whose time (plus network grace) has run out."""
    grace = timedelta(seconds=settings.ANSWER_GRACE_SECONDS)
    changed = False
    for response in attempt.responses.filter(answered_at__isnull=True):
        if at > _deadline(response) + grace:
            changed |= _close(response, answered_at=_deadline(response), timed_out=True)
    if changed:
        _refresh_attempt(attempt)


# --- public API --------------------------------------------------------------

def start_next(user) -> dict:
    """Begin the next unanswered question (idempotent: if one is already running it just returns it)."""
    now = clock.now()
    day = clock.today(now)
    questions = todays_questions(day)
    if questions is None:
        raise GameError("not_ready", "Today's questions aren't ready yet. Check back soon.", 409)

    with transaction.atomic():
        attempt, _ = Attempt.objects.get_or_create(user=user, date=day)
        _settle(attempt, now)
        taken = {r.position: r for r in attempt.responses.all()}
        if any(r.answered_at is None for r in taken.values()):
            return get_state(user)
        upcoming = next((q for q in questions if q.position not in taken), None)
        if upcoming is not None:
            try:
                with transaction.atomic():
                    Response.objects.get_or_create(
                        attempt=attempt,
                        question=upcoming,
                        defaults={"position": upcoming.position, "served_at": now},
                    )
            except IntegrityError:
                pass  # a parallel request created it first; same outcome
    return get_state(user)


def submit_answer(user, question_id: int, raw) -> tuple[dict, dict]:
    if not isinstance(raw, str):
        raise GameError("bad_answer", "Answer must be text.")
    raw = " ".join(raw.split())  # collapse whitespace/newlines/control gaps
    if len(raw) > MAX_ANSWER_LEN:
        raise GameError("too_long", f"Answers can be at most {MAX_ANSWER_LEN} characters.")
    now = clock.now()
    rejected = None

    with transaction.atomic():
        response = (
            Response.objects.select_for_update(of=("self",))
            .select_related("attempt", "question")
            .filter(attempt__user=user, question_id=question_id)
            .first()
        )
        if response is None:
            raise GameError("not_started", "That question hasn't been started.", 409)
        if response.answered_at is not None:
            raise GameError("already_answered", "You've already answered this question.", 409)

        grace = timedelta(seconds=settings.ANSWER_GRACE_SECONDS)
        if now > _deadline(response) + grace:
            _close(response, answered_at=_deadline(response), timed_out=True)
        else:
            answers = list(response.question.answers.all())
            matched, normalized = match_answer(raw, answers)
            if matched is None:
                # Not close to anything in the pool: turn it away, keep the clock running.
                used = response.rejects + 1
                Response.objects.filter(pk=response.pk).update(rejects=F("rejects") + 1)
                if used >= settings.MAX_REJECTS:
                    _close(response, answered_at=now, raw=raw, normalized=normalized)
                else:
                    # The clock held still while we checked: push the start forward by however long that took,
                    # so the player gets back exactly the time the check used.
                    spent = max(timedelta(0), clock.now() - now)
                    Response.objects.filter(pk=response.pk).update(served_at=F("served_at") + spent)
                    left = max(0.0, (_deadline(response) + spent - clock.now()).total_seconds())
                    rejected = (settings.MAX_REJECTS - used, round(left, 2))
            elif not _close(response, answered_at=now, raw=raw, normalized=normalized, matched=matched):
                raise GameError("already_answered", "You've already answered this question.", 409)
        if rejected is None:
            _refresh_attempt(response.attempt)

    if rejected is not None:
        tries, left = rejected
        raise GameError(
            "no_match",
            "That isn't in the answer pool. Try another answer." + (f" ({tries} tries left)" if tries < 3 else ""),
            422,
            tries_left=tries,
            seconds_left=left,
        )

    state = get_state(user)
    result = next((a for a in state["answered"] if a["question_id"] == question_id), None)
    return state, result


def day_number(day) -> int:
    """1-based day index for share text (circle!krillion #N)."""
    return (day - settings.GAME_EPOCH).days + 1


def share_text(attempt: Attempt, responses) -> str:
    """Spoiler-free: day number, score, one colour square per question. Never any answer text."""
    by_position = {r.position: r.tier for r in responses if r.answered_at}
    row = "".join(tier_info(by_position.get(p, 0)).emoji for p in range(1, settings.QUESTIONS_PER_DAY + 1))
    return (
        f"circle!krillion #{day_number(attempt.date)}\n"
        f"{attempt.score}\n"
        f"\n"
        f"{row}"
    )


def share_url(attempt: Attempt) -> str:
    name = quote(attempt.user.display_name, safe="")
    return f"{settings.SITE_URL}/u/{name}/{attempt.date.isoformat()}/"


def _entry(response: Response) -> dict:
    """What the player may see about an answered question while the day is still running:
    what they typed and which pool answer it counted as. Never a tier or points."""
    return {
        "question_id": response.question_id,
        "position": response.position,
        "prompt": response.question.prompt,
        "answer": response.raw_answer,
        "matched": response.matched.text if response.matched else None,
        "timed_out": response.timed_out,
    }


def pending_reveal(user) -> Attempt | None:
    """The player's most recent scored day they haven't watched yet."""
    if not getattr(user, "is_authenticated", False):
        return None
    return (
        Attempt.objects.filter(user=user, settled=True, revealed_at__isnull=True, responses__isnull=False)
        .order_by("-date")
        .distinct()
        .first()
    )


def mark_revealed(attempt: Attempt) -> None:
    Attempt.objects.filter(pk=attempt.pk, revealed_at__isnull=True).update(revealed_at=clock.now())


def results_for(attempt: Attempt) -> dict:
    """Everything the reveal animation and the results page need for one scored day."""
    responses = list(attempt.responses.select_related("question", "matched").order_by("position"))
    items = []
    for response in responses:
        question = response.question
        answers = list(question.answers.all())
        total = sum(a.plays for a in answers)
        tier = tier_info(response.tier)
        crowd = [
            {
                "text": a.text,
                "plays": a.plays,
                "share": round(100 * a.plays / total, 1) if total else 0,
                "tier": a.final_tier or 0,
                "mine": response.matched_id == a.pk,
            }
            for a in sorted(answers, key=lambda a: (-a.plays, a.text))
            if a.plays or response.matched_id == a.pk
        ]
        mine = next((row for row in crowd if row["mine"]), None)
        items.append(
            {
                "position": response.position,
                "prompt": question.prompt,
                "answer": response.raw_answer,
                "matched": response.matched.text if response.matched else None,
                "timed_out": response.timed_out,
                "tier": tier.level,
                "tier_name": tier.name,
                "rarity": tier.rarity,
                "emoji": tier.emoji,
                "points": response.points,
                "share": mine["share"] if mine else None,
                "plays": mine["plays"] if mine else 0,
                "total": total,
                "crowd": crowd[:8],
            }
        )

    field = Attempt.objects.filter(date=attempt.date, settled=True).filter(
        Q(user__is_public=True) | Q(user=attempt.user)
    )
    return {
        "date": attempt.date.isoformat(),
        "day_number": day_number(attempt.date),
        "score": attempt.score,
        "max_score": settings.QUESTIONS_PER_DAY * MAX_POINTS,
        "rank": field.filter(score__gt=attempt.score).count() + 1,
        "players": field.count(),
        "revealed": attempt.revealed_at is not None,
        "items": items,
        "share": {"text": share_text(attempt, responses), "url": share_url(attempt)},
    }


def get_state(user) -> dict:
    now = clock.now()
    day = clock.today(now)
    n = settings.QUESTIONS_PER_DAY
    state = {
        "date": day.isoformat(),
        "total_questions": n,
        "question_seconds": settings.QUESTION_SECONDS,
        "server_now_ms": int(now.timestamp() * 1000),
        "next_reset_ms": int(clock.next_reset(now).timestamp() * 1000),
        "ready": todays_questions(day) is not None,
        "status": "not_started",
        "answered": [],
        "current": None,
        "finished": False,
        "pending_reveal": None,
    }
    waiting = pending_reveal(user)
    if waiting is not None:
        state["pending_reveal"] = waiting.date.isoformat()

    attempt = Attempt.objects.select_related("user").filter(user=user, date=day).first()
    if attempt is None:
        return state
    _settle(attempt, now)

    responses = list(attempt.responses.select_related("question", "matched").order_by("position"))
    answered = [r for r in responses if r.answered_at is not None]
    active = next((r for r in responses if r.answered_at is None), None)
    state["answered"] = [_entry(r) for r in answered]
    state["ready"] = True

    if active is not None:
        state["status"] = "active"
        left = (_deadline(active) - now).total_seconds()
        state["current"] = {
            "question_id": active.question_id,
            "position": active.position,
            "prompt": active.question.prompt,
            "hint": active.question.hint,
            "seconds_left": round(max(0.0, left), 2),
            "tries_left": max(0, settings.MAX_REJECTS - active.rejects),
        }
    elif len(answered) >= n:
        state["status"] = "finished"
        state["finished"] = True
    else:
        state["status"] = "between"
    return state

MAX_SUGGESTIONS_PER_QUESTION = 5
PLAYER_ADDED_CAP = 40  # answers players can add to one question by themselves; after that it goes to staff review


def suggest_answer(user, question_id: int, raw) -> dict:
    """A player who has finished their set suggests an answer a question should have accepted.
    It goes straight into the question's answer pool (so anyone still playing it can use it), unless
    it's already covered or the question has had its share of player-added answers, in which case it
    waits for staff. It never changes a score that has already been worked out."""
    text = " ".join(str(raw or "").split())
    if not text:
        raise GameError("empty", "Type an answer first.")
    if len(text) > MAX_ANSWER_LEN:
        raise GameError("too_long", f"Keep it under {MAX_ANSWER_LEN} characters.")
    key = compact(text)
    if not key:
        raise GameError("empty", "Type an answer first.")

    response = (
        Response.objects.select_related("attempt", "question")
        .filter(attempt__user=user, question_id=question_id, answered_at__isnull=False)
        .order_by("-attempt__date")
        .first()
    )
    if response is None:
        raise GameError("not_played", "You can only suggest answers for questions you played.", 403)
    done = response.attempt.responses.filter(answered_at__isnull=False).count()
    if done < settings.QUESTIONS_PER_DAY:
        raise GameError("not_finished", "Finish all of today's questions first.", 403)

    question = response.question
    mine = AnswerSuggestion.objects.filter(question=question, user=user)
    if mine.filter(key=key).exists():
        return {"ok": True, "repeat": True, "added": False, "left": max(0, MAX_SUGGESTIONS_PER_QUESTION - mine.count())}
    answers = list(question.answers.all())
    covered, _ = match_answer(text, answers)
    if covered is not None:
        raise GameError("already_accepted", f"That already counts. It matches “{covered.text}”.", 409)
    if mine.count() >= MAX_SUGGESTIONS_PER_QUESTION:
        raise GameError("limit", "You've sent the most suggestions allowed for this question.", 429)

    auto = (
        AnswerSuggestion.objects.filter(question=question, status=AnswerSuggestion.Status.ADDED).count()
        < PLAYER_ADDED_CAP
    )
    try:
        with transaction.atomic():
            AnswerSuggestion.objects.create(
                question=question,
                user=user,
                text=text,
                status=AnswerSuggestion.Status.ADDED if auto else AnswerSuggestion.Status.PENDING,
            )
            if auto:
                pool.add_rows(question, [{"text": text, "aliases": []}])
    except IntegrityError:  # double click
        auto = False
    return {"ok": True, "repeat": False, "added": auto, "left": max(0, MAX_SUGGESTIONS_PER_QUESTION - mine.count())}
