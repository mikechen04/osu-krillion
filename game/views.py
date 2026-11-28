import hmac
import json
import re
from datetime import date, timedelta
from functools import wraps

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from core.ratelimit import ratelimit

from . import clock, leaderboard, scheduling, services, settlement
from .models import Attempt
from .tiers import MAX_POINTS, TIERS, tier_info


# --- JSON API ---------------------------------------------------------------

def _error(code: str, message: str, status: int, **extra):
    return JsonResponse({"error": {"code": code, "message": message, **extra}}, status=status)


def api(method: str):
    """Shared plumbing for the game endpoints: auth, method, error format."""

    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method != method:
                return _error("method_not_allowed", f"Use {method}.", 405)
            if not request.user.is_authenticated:
                return _error("auth_required", "Sign in with osu! to play.", 401)
            try:
                return view(request, *args, **kwargs)
            except services.GameError as exc:
                return _error(exc.code, exc.message, exc.status, **exc.extra)

        return wrapped

    return decorator


@api("GET")
@ratelimit("api_state", user=120, ip=300)
def api_state(request):
    settlement.kick()
    return JsonResponse(services.get_state(request.user))


@api("POST")
@ratelimit("api_next", user=30, ip=90)
def api_next(request):
    return JsonResponse(services.start_next(request.user))


@api("POST")
@ratelimit("api_answer", user=30, ip=90)
def api_answer(request):
    if len(request.body) > 2048:
        return _error("too_large", "Request too large.", 413)
    try:
        payload = json.loads(request.body or b"{}")
        question_id = payload["question_id"]
        answer = payload.get("answer", "")
    except (ValueError, KeyError, TypeError, AttributeError):
        return _error("bad_request", "Malformed request.", 400)
    if not isinstance(question_id, int) or isinstance(question_id, bool):
        return _error("bad_request", "Malformed request.", 400)
    state, result = services.submit_answer(request.user, question_id, answer)
    return JsonResponse({**state, "result": result})


@api("POST")
@ratelimit("api_suggest_answer", user=40, ip=120)
def api_suggest_answer(request):
    if len(request.body) > 2048:
        return _error("too_large", "Request too large.", 413)
    try:
        payload = json.loads(request.body or b"{}")
        question_id = payload["question_id"]
        text = payload.get("text", "")
    except (ValueError, KeyError, TypeError, AttributeError):
        return _error("bad_request", "Malformed request.", 400)
    if not isinstance(question_id, int) or isinstance(question_id, bool):
        return _error("bad_request", "Malformed request.", 400)
    return JsonResponse(services.suggest_answer(request.user, question_id, text))


@api("GET")
@ratelimit("api_results", user=60, ip=180)
def api_results(request, day: date):
    attempt = Attempt.objects.filter(user=request.user, date=day, settled=True).first()
    if attempt is None:
        return _error("not_ready", "Those results aren't in yet.", 404)
    return JsonResponse(services.results_for(attempt))


@api("POST")
@ratelimit("api_seen", user=60, ip=180)
def api_results_seen(request, day: date):
    attempt = Attempt.objects.filter(user=request.user, date=day, settled=True).first()
    if attempt is None:
        return _error("not_ready", "Those results aren't in yet.", 404)
    services.mark_revealed(attempt)
    return JsonResponse({"ok": True})


@csrf_exempt
@require_http_methods(["GET", "POST"])
def internal_settle(request):
    """For a cron pinger: score any finished days. Guarded by SETTLE_TOKEN (Bearer header or ?token=)."""
    token = settings.SETTLE_TOKEN
    given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip() or request.GET.get("token", "")
    if not token or not hmac.compare_digest(given.encode(), token.encode()):
        raise Http404
    scheduling.ensure_day(clock.today(), allow_random=True)  # also makes sure the new day has its questions
    done = settlement.settle_all()
    return JsonResponse({"settled": [d.isoformat() for d in done]})


# --- Pages ------------------------------------------------------------------

@login_required
def play(request):
    settlement.kick()
    return render(request, "game/play.html")


@login_required
def results_page(request, day: date | None = None):
    """The reveal. With no date it picks the newest day the player hasn't watched, else the newest scored one."""
    settlement.kick()
    attempt = None
    if day is not None:
        attempt = Attempt.objects.filter(user=request.user, date=day, settled=True).first()
    else:
        attempt = services.pending_reveal(request.user) or (
            Attempt.objects.filter(user=request.user, settled=True, responses__isnull=False).order_by("-date").first()
        )
    today = clock.today()
    played_today = Attempt.objects.filter(user=request.user, date=today).exists()
    return render(
        request,
        "game/results.html",
        {
            "attempt": attempt,
            "day": attempt.date if attempt else day,
            "played_today": played_today,
            "tier_names_json": json.dumps({t.level: t.name for t in TIERS.values() if t.level}),
        },
    )


COUNTRY_RE = re.compile(r"^[A-Za-z]{2}$")


@require_GET
def leaderboard_page(request):
    settlement.kick()
    today = clock.today()
    period = request.GET.get("tab", "daily")
    if period not in leaderboard.PERIODS:
        period = "daily"
    country = request.GET.get("country", "")
    country = country.upper() if COUNTRY_RE.match(country) else ""

    # Scores only exist once a day has been scored, so the daily board shows the latest finished day.
    last_scored = today - timedelta(days=1)
    day = today
    if period == "daily":
        try:
            day = date.fromisoformat(request.GET.get("date", ""))
        except ValueError:
            day = last_scored
        day = min(day, last_scored)

    data = leaderboard.build(period, day=day, country=country, me=request.user)
    context = {
        "period": period,
        "country": country,
        "countries": leaderboard.countries(),
        "day": day,
        "prev_day": day - timedelta(days=1),
        "next_day": day + timedelta(days=1) if day < last_scored else None,
        "week": clock.week_bounds(today) if period == "weekly" else None,
        "max_score": settings.QUESTIONS_PER_DAY * MAX_POINTS,
        **data,
    }
    return render(request, "game/leaderboard.html", context)


def share_page(request, username: str, day: date):
    """Public, spoiler-free result page. Shows the score and tier row only, never answers."""
    User = get_user_model()
    user = User.objects.filter(osu_username__iexact=username, is_public=True).order_by("-last_login").first()
    if user is None and username.isdigit():
        user = User.objects.filter(osu_id=int(username), is_public=True).first()
    if user is None:
        raise Http404
    attempt = Attempt.objects.complete().filter(user=user, date=day).first()
    if attempt is None:
        raise Http404

    by_position = {r.position: r.tier for r in attempt.responses.exclude(answered_at=None)}
    tiers = [tier_info(by_position.get(p, 0)) for p in range(1, settings.QUESTIONS_PER_DAY + 1)]
    max_score = settings.QUESTIONS_PER_DAY * MAX_POINTS
    return render(
        request,
        "game/share.html",
        {
            "player": user,
            "attempt": attempt,
            "tiers": tiers,
            "emoji_row": "".join(t.emoji for t in tiers),
            "max_score": max_score,
            "page_url": f"{settings.SITE_URL}{request.path}",
        },
    )
