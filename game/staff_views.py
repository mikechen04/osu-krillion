"""Staff area: approve or deny questions, write questions, edit answer pools. Rarity is never set by
hand (it is worked out after each day from what players answer). Only the owner manages moderators."""

import json
from datetime import timedelta
from functools import wraps

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db.models import Count, Min, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from accounts import roles
from game.models import AnswerSuggestion, Attempt, DayResult, Question

from . import aifill, clock, llm, pool, scheduling, settlement, submissions
from .matching import compact
from .staff_forms import QuestionForm

User = get_user_model()
PAGE_SIZE = 25
SHOW = {
    "pending": Question.Status.PENDING,
    "approved": Question.Status.APPROVED,
    "denied": Question.Status.REJECTED,
}


def _moderator_required(view):
    """Question tools: moderators, admins and the owner."""

    @staff_member_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if roles.is_moderator(request.user):
            return view(request, *args, **kwargs)
        messages.error(request, "Only moderators can use the staff area.")
        return redirect("home")

    return wrapped


def _admin_required(view):
    """Score tools: admins and the owner."""

    @staff_member_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not roles.is_admin(request.user):
            messages.error(request, "Only admins can calculate scores.")
            return redirect("staff_home")
        return view(request, *args, **kwargs)

    return wrapped


def _owner_required(view):
    """Team page: soft kitten only."""

    @staff_member_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not roles.is_owner(request.user):
            messages.error(request, "Only the site owner can add or remove moderators.")
            return redirect("staff_home")
        return view(request, *args, **kwargs)

    return wrapped


def _context(request, **extra):
    counts = {key: _listed(status).count() for key, status in SHOW.items()}
    return {
        "is_owner": roles.is_owner(request.user),
        "can_score": roles.is_admin(request.user),
        "counts": counts,
        "min_pool": scheduling.MIN_POOL,
        **extra,
    }


def _state_label(question: Question) -> str:
    today = clock.today()
    if question.status == Question.Status.PENDING:
        return "waiting for review"
    if question.status == Question.Status.REJECTED:
        return "denied"
    if question.date is None:
        return "approved, queued"
    if question.date == today:
        return "live today"
    if question.date > today:
        return f"up next, {question.date.isoformat()}"
    return f"played {question.date.isoformat()}"


def _listed(status):
    """Questions for a review tab. Approved ones from days that are already over are history, not queue."""
    qs = Question.objects.filter(status=status)
    if status == Question.Status.APPROVED:
        qs = qs.filter(Q(date__isnull=True) | Q(date__gte=clock.today()))
    return qs


def _approve(question: Question) -> bool:
    if question.answers.count() < scheduling.MIN_POOL:
        return False
    question.status = Question.Status.APPROVED
    question.save(update_fields=["status"])
    submissions.mirror_review(question, approved=True)
    scheduling.ensure_upcoming(2)
    return True


def _deny(question: Question) -> bool:
    if question.date and question.date <= clock.today():
        return False  # players have already seen it
    question.status = Question.Status.REJECTED
    question.date = question.position = None
    question.save(update_fields=["status", "date", "position"])
    submissions.mirror_review(question, approved=False)
    return True


def _decide(request, question: Question, action: str) -> bool:
    """Shared by the list buttons and the edit form. Returns True if it did something."""
    if action == "approve":
        if _approve(question):
            messages.success(request, "Approved. It will be used automatically on an upcoming day.")
            return True
        messages.error(request, f"Needs at least {scheduling.MIN_POOL} answers in its pool before it can be approved.")
    elif action == "deny":
        if _deny(question):
            messages.success(request, "Denied.")
            return True
        messages.error(request, "That question has already been played, so it can't be denied.")
    elif action == "reopen":
        if question.date and question.date <= clock.today():
            messages.error(request, "That question has already been played.")
        else:
            question.status = Question.Status.PENDING
            question.date = question.position = None
            question.save(update_fields=["status", "date", "position"])
            messages.success(request, "Moved back to review.")
            return True
    return False


@_moderator_required
def staff_home(request):
    submissions.sync_pending_suggestions()
    show = request.GET.get("show", "pending")
    if show not in SHOW:
        show = "pending"
    qs = (
        _listed(SHOW[show])
        .prefetch_related("answers")
        .select_related("submitted_by")
        .annotate(player_answers=Count("answer_suggestions", filter=Q(answer_suggestions__status="pending"), distinct=True))
    )
    qs = qs.order_by("created_at", "id") if show == "pending" else qs.order_by("-created_at", "-id")
    page = Paginator(qs, PAGE_SIZE).get_page(request.GET.get("page"))
    cards = []
    for question in page:
        answers = list(question.answers.all())
        cards.append(
            {
                "q": question,
                "state": _state_label(question),
                "live": question.status == Question.Status.APPROVED and question.date == clock.today(),
                "preview": [a.text for a in answers[:10]],
                "more": max(0, len(answers) - 10),
                "size": len(answers),
            }
        )
    return render(
        request,
        "staff/home.html",
        _context(
            request,
            tab=show,
            show=show,
            page=page,
            cards=cards,
            queue=scheduling.queue_size(),
            days_covered=scheduling.days_covered(),
            results=list(DayResult.objects.all()[:5]),
            llm_ready=llm.llm_configured(),
            fill=aifill.overview(aifill.DEFAULT_TARGET) if show == "approved" and roles.is_admin(request.user) else None,
            fill_targets=aifill.TARGETS,
        ),
    )


@_moderator_required
@require_POST
def staff_decide(request, pk: int):
    question = get_object_or_404(Question, pk=pk)
    _decide(request, question, request.POST.get("action", ""))
    show = request.POST.get("show", "pending")
    return redirect(f"{reverse('staff_home')}?show={show if show in SHOW else 'pending'}")


def _save(request, form: QuestionForm, question: Question | None):
    """Create or update from a valid form. Returns the saved question."""
    data = form.cleaned_data
    if question is None:
        question = Question(source="staff", submitted_by=request.user, status=Question.Status.PENDING)
        question.prompt, question.hint = data["prompt"], data["hint"].strip()
        question.save()
    else:
        question.prompt, question.hint = data["prompt"], data["hint"].strip()
        question.save(update_fields=["prompt", "hint"])
    pool.save_pool(question, data["rows"])
    for warning in data["warnings"]:
        messages.warning(request, warning)
    dupes = question.duplicate_keys()
    if dupes:
        messages.warning(request, "These spellings appear under more than one answer: " + ", ".join(dupes))
    return question


@_moderator_required
@require_http_methods(["GET", "POST"])
def staff_question_new(request):
    form = QuestionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        action = request.POST.get("action", "save")
        if action == "approve" and not form.require_pool():
            pass
        else:
            question = _save(request, form, None)
            if action == "approve":
                _decide(request, question, "approve")
                return redirect("staff_home")
            messages.success(request, "Saved. It's waiting in Review.")
            return redirect("staff_home")
    return render(
        request,
        "staff/question_edit.html",
        _context(request, tab="add", form=form, question=None, llm_ready=llm.llm_configured()),
    )


@_moderator_required
@require_http_methods(["GET", "POST"])
def staff_question_edit(request, pk: int):
    question = get_object_or_404(Question.objects.prefetch_related("answers"), pk=pk)
    initial = {"prompt": question.prompt, "hint": question.hint, "pool": pool.pool_text(question)}
    form = QuestionForm(request.POST or None, initial=initial)
    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action == "deny":
            _decide(request, question, "deny")
            return redirect("staff_home")
        if form.is_valid():
            if action == "approve" and not form.require_pool():
                pass
            else:
                _save(request, form, question)
                if action == "approve":
                    _decide(request, question, "approve")
                else:
                    messages.success(request, "Saved.")
                if action == "approve":
                    return redirect("staff_home")
                return redirect("staff_question_edit", pk=question.pk)
    player_answers = list(
        question.answer_suggestions.filter(status=AnswerSuggestion.Status.PENDING)
        .values("key")
        .annotate(text=Min("text"), n=Count("id"))
        .order_by("-n", "text")
    )
    added_by_players = list(
        question.answer_suggestions.filter(status=AnswerSuggestion.Status.ADDED)
        .values("key")
        .annotate(text=Min("text"), n=Count("id"))
        .order_by("text")
    )
    played = [a for a in question.answers.all() if a.plays]
    played.sort(key=lambda a: (-a.plays, a.text))
    return render(
        request,
        "staff/question_edit.html",
        _context(
            request,
            tab="add",
            form=form,
            question=question,
            state=_state_label(question),
            played=played,
            player_answers=player_answers,
            added_by_players=added_by_players,
            llm_ready=llm.llm_configured(),
        ),
    )


@_moderator_required
@require_POST
def staff_ai_answers(request):
    """JSON: grow the pool with more answers and spellings. Nothing is saved until staff press Save."""
    try:
        payload = json.loads(request.body.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "That request wasn't valid."}, status=400)
    prompt = " ".join(str(payload.get("prompt") or "").split())
    if len(prompt) < 8:
        return JsonResponse({"error": "Write the question first."}, status=400)
    rows, _ = pool.parse_pool(str(payload.get("pool") or ""))
    provider = llm.parse_extra_provider(payload)
    if not llm.llm_configured(extra=provider):
        return JsonResponse({"error": "No AI key is set up. Add the server key, or paste another provider key below."}, status=503)
    suggestions, via, err = llm.expand_pool_result(prompt, rows, extra=provider)
    if suggestions is None:
        return JsonResponse(
            {"error": err or "The AI didn't answer. Try again in a moment, or try another provider key."},
            status=502,
        )
    merged, added = pool.merge_rows(rows, suggestions)
    return JsonResponse({"pool": pool.rows_to_text(merged), "added": added, "total": len(merged), "via": via})


@_owner_required
def staff_team(request):
    return render(
        request,
        "staff/team.html",
        _context(request, tab="team", team=list(roles.team_queryset())),
    )


@_owner_required
@require_POST
def staff_set_role(request):
    who = (request.POST.get("who") or "").strip()
    role = (request.POST.get("role") or "").strip().lower()
    if role not in {roles.ROLE_PLAYER, roles.ROLE_MODERATOR}:
        messages.error(request, "You can only add or remove moderators here.")
        return redirect("staff_team")

    user = None
    if who.isdigit():
        user = User.objects.filter(osu_id=int(who)).first()
    if user is None:
        user = User.objects.filter(osu_username__iexact=who).first()
    if user is None:
        messages.error(request, "No such player. They need to sign in once first.")
        return redirect("staff_team")

    if roles.is_owner(user) or roles.is_admin(user):
        messages.error(request, "That account's role can't be changed here.")
        return redirect("staff_team")

    roles.set_role(user, role)
    messages.success(request, f"{user.display_name} is now {'a moderator' if role == roles.ROLE_MODERATOR else 'a regular player'}.")
    return redirect("staff_team")


def _score_days(limit: int = 7) -> list[dict]:
    """Recent days that have players, with whether they've been scored yet."""
    rows = (
        Attempt.objects.values("date")
        .annotate(players=Count("id"), waiting=Count("id", filter=Q(settled=False)))
        .order_by("-date")[:limit]
    )
    results = {r.date: r for r in DayResult.objects.filter(date__in=[row["date"] for row in rows])}
    today = clock.today()
    days = []
    for row in rows:
        result = results.get(row["date"])
        if row["waiting"] == 0 and result is not None and result.status == DayResult.Status.DONE:
            state = "scored with " + ("AI" if result.method == "llm" else "the plain rules")
        elif row["date"] >= today:
            state = "still being played"
        else:
            state = "waiting to be scored"
        days.append({"date": row["date"], "players": row["players"], "state": state, "live": row["date"] >= today})
    return days


@_admin_required
def staff_admin(request):
    """Admin-only page: calculate scores and the AI answer filler."""
    return render(
        request,
        "staff/admin.html",
        _context(
            request,
            tab="admin",
            results=list(DayResult.objects.all()[:5]),
            score_days=_score_days(),
            reset_days=[clock.today() - timedelta(days=n) for n in range(3)],
        ),
    )


@_admin_required
@require_POST
def staff_settle(request):
    """Calculate a day's scores now. Admins only. 'ai' asks the model to adjust rarities; 'rules' never calls it."""
    from datetime import date as date_cls

    try:
        day = date_cls.fromisoformat(request.POST.get("day", ""))
    except ValueError:
        messages.error(request, "Pick a day first.")
        return redirect("staff_admin")
    mode = request.POST.get("mode", "ai")
    use_llm = mode != "rules"
    if not Attempt.objects.filter(date=day).exists():
        messages.error(request, "Nobody played that day.")
        return redirect("staff_admin")
    result = settlement.settle_day(day, use_llm=use_llm, force=True)
    when = day.strftime("%b %d").replace(" 0", " ")
    if result is None:
        messages.error(request, "That day couldn't be scored. Try again.")
    else:
        head = f"{when} scored for {result.players} player{'s' if result.players != 1 else ''}"
        tail = " Players can see their results now."
        if not use_llm:
            messages.success(request, f"{head} without the AI.{tail}")
        elif result.method == "llm":
            messages.success(request, f"{head} with the AI.{tail}")
        elif result.note == "nothing_to_compare":
            messages.success(
                request,
                f"{head}. The AI wasn't needed: on every question players gave only one different answer, "
                f"so there was nothing to compare yet.{tail}",
            )
        elif result.note == "no_key":
            messages.warning(request, f"{head} without the AI because no AI key is set up.{tail}")
        else:
            messages.warning(request, f"{head} without the AI because it didn't answer. You can press the button again to retry.{tail}")
    return redirect("staff_admin")


@_admin_required
@require_http_methods(["GET", "POST"])
def staff_ai_fill_step(request):
    """JSON. GET: how many approved questions are below a target. POST: one batch of AI answers for one
    approved question (the page calls this repeatedly)."""
    if request.method == "GET":
        exclude = aifill.clean_exclude(request.GET.getlist("exclude") or request.GET.get("exclude"))
        return JsonResponse(aifill.overview(aifill.clean_target(request.GET.get("target")), exclude=exclude))
    try:
        payload = json.loads(request.body.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "That request wasn't valid."}, status=400)
    provider = llm.parse_extra_provider(payload)
    if not llm.llm_configured(extra=provider):
        return JsonResponse({"error": "No AI key is set up. Add the server key, or paste another provider key below."}, status=503)
    exclude = aifill.clean_exclude(payload.get("exclude"))
    return JsonResponse(
        aifill.step(payload.get("target"), bool(payload.get("retry_full")), provider=provider, exclude=exclude)
    )


@_moderator_required
@require_POST
def staff_answer_suggestion(request, pk: int):
    """Add a player-suggested answer to the question's pool, or dismiss it."""
    question = get_object_or_404(Question, pk=pk)
    action = request.POST.get("action")
    wanted = AnswerSuggestion.Status.ADDED if action == "remove" else AnswerSuggestion.Status.PENDING
    pending = question.answer_suggestions.filter(status=wanted, key=request.POST.get("key", ""))
    first = pending.first()
    if first is None:
        messages.error(request, "That suggestion is already handled.")
        return redirect("staff_question_edit", pk=pk)
    if action == "remove":
        gone = [a for a in question.answers.all() if compact(a.text) == first.key]
        for answer in gone:
            answer.delete()
        pending.update(status=AnswerSuggestion.Status.DISMISSED)
        messages.success(request, f"Removed “{first.text}” from the answer pool.")
    elif action == "add":
        pool.add_rows(question, [{"text": first.text, "aliases": []}])
        pending.update(status=AnswerSuggestion.Status.ADDED)
        messages.success(request, f"Added “{first.text}” to the answer pool.")
    else:
        pending.update(status=AnswerSuggestion.Status.DISMISSED)
        messages.success(request, "Dismissed.")
    return redirect("staff_question_edit", pk=pk)


@_admin_required
@require_POST
def staff_reset_day(request):
    """Wipe one player's attempt for a day so they can play it again (for testing, or to fix a mess)."""
    from datetime import date as date_cls

    name = request.POST.get("player", "").strip()
    try:
        day = date_cls.fromisoformat(request.POST.get("day", ""))
    except ValueError:
        messages.error(request, "Pick a day first.")
        return redirect("staff_admin")
    User = get_user_model()
    user = (
        User.objects.filter(osu_username__iexact=name).first() or User.objects.filter(username__iexact=name).first()
        if name
        else None
    )
    if user is None:
        messages.error(request, f"No player called “{name}”." if name else "Type the player's osu! name.")
        return redirect("staff_admin")
    deleted, _ = Attempt.objects.filter(user=user, date=day).delete()
    when = day.strftime("%b %d").replace(" 0", " ")
    if deleted:
        messages.success(request, f"{user.display_name}'s {when} game was cleared. They can play it again now.")
    else:
        messages.warning(request, f"{user.display_name} hasn't played on {when}, so there was nothing to clear.")
    return redirect("staff_admin")
