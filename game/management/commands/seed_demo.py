"""Local testing: approve some starter questions, and optionally fake a finished day.

  python manage.py seed_demo                      # approve enough starter questions for a few days
  python manage.py seed_demo --simulate 40        # also invent 40 players who played yesterday, then score it

Fake players answer with a spread (a few very popular answers, a long tail of rare ones), so the
scoring has something to chew on. Players are named "demo player N" and can be removed by re-running
with --reset.
"""

import random
from datetime import timedelta

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction

from accounts.models import User
from game import clock, scheduling, settlement
from game.models import Attempt, Question, Response

DEMO_BASE_ID = 910000


class Command(BaseCommand):
    help = "Approve starter questions; optionally simulate a finished day."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=3, help="How many days of questions to approve (default 3).")
        parser.add_argument("--simulate", type=int, default=0, help="Fake this many players who played yesterday.")
        parser.add_argument("--reset", action="store_true", help="Remove earlier demo players and their plays first.")
        parser.add_argument("--no-llm", action="store_true", help="Score the simulated day with the plain rules.")

    def handle(self, *args, days, simulate, reset, no_llm, **options):
        n = 3
        if reset:
            User.objects.filter(osu_id__gte=DEMO_BASE_ID, osu_id__lt=DEMO_BASE_ID + 10000).delete()
        call_command("seed_questions", verbosity=0)
        # Approve just as many starter questions as the demo days need.
        need = (days + (1 if simulate else 0)) * n
        approved = Question.objects.filter(status=Question.Status.APPROVED).count()
        if approved < need:
            ids = list(Question.objects.filter(status=Question.Status.PENDING, source="generated").values_list("pk", flat=True)[: need - approved])
            Question.objects.filter(pk__in=ids).update(status=Question.Status.APPROVED)
        scheduling.ensure_upcoming(days)

        if simulate:
            self._simulate(simulate, no_llm)
        self.stdout.write(self.style.SUCCESS("Demo ready."))

    @transaction.atomic
    def _simulate(self, count, no_llm):
        yesterday = clock.today() - timedelta(days=1)
        if not Question.objects.filter(date=yesterday).exists():
            picked = list(
                Question.objects.filter(status=Question.Status.APPROVED, date__isnull=True).order_by("created_at", "id")[:3]
            )
            for position, question in enumerate(picked, start=1):
                question.date, question.position = yesterday, position
                question.save(update_fields=["date", "position"])
        questions = list(Question.objects.filter(date=yesterday).order_by("position"))
        if not questions:
            self.stdout.write("No questions to play.")
            return
        rng = random.Random(7)
        now = clock.now()
        for i in range(count):
            user, _ = User.objects.get_or_create(
                osu_id=DEMO_BASE_ID + i,
                defaults={"username": f"demo{i}", "osu_username": f"demo player {i + 1}"},
            )
            attempt, created = Attempt.objects.get_or_create(user=user, date=yesterday)
            if not created:
                continue
            for question in questions:
                answers = list(question.answers.all())
                # Zipf-ish: early answers in the pool are far more popular than late ones.
                weights = [1 / (rank + 1) ** 1.3 for rank in range(len(answers))]
                choice = rng.choices(answers, weights)[0] if rng.random() > 0.08 else None
                Response.objects.create(
                    attempt=attempt,
                    question=question,
                    position=question.position,
                    served_at=now - timedelta(days=1),
                    answered_at=now - timedelta(days=1),
                    raw_answer=choice.text if choice else "",
                    normalized=choice.text.lower() if choice else "",
                    matched=choice,
                    timed_out=choice is None,
                )
            Attempt.objects.filter(pk=attempt.pk).update(finished_at=now - timedelta(days=1))
        result = settlement.settle_day(yesterday, use_llm=not no_llm, force=True)
        self.stdout.write(f"Scored yesterday ({yesterday}) for {result.players} players using {result.method}.")
