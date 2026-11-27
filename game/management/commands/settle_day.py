"""Score a finished day now: count what players answered, set rarities, give out points.

  python manage.py settle_day                  # every finished day that still has unscored attempts
  python manage.py settle_day --date 2026-11-26
  python manage.py settle_day --date 2026-11-26 --force     # score it again
  python manage.py settle_day --no-llm         # rules only, no AI call
  python manage.py settle_day --date 2026-11-26 --dry-run   # show what the AI would assign, save nothing

The site also does this by itself after midnight UTC, so this is for cron jobs and for testing.
"""

from datetime import date as date_cls

from django.core.management.base import BaseCommand, CommandError

from game import llm, settlement


class Command(BaseCommand):
    help = "Score finished days."

    def add_arguments(self, parser):
        parser.add_argument("--date", dest="day", help="YYYY-MM-DD (default: every unscored finished day)")
        parser.add_argument("--force", action="store_true", help="Re-score even if the day is done (or still running).")
        parser.add_argument("--dry-run", action="store_true", help="Print the rarities (and whether the AI was used) without saving.")
        parser.add_argument("--no-llm", action="store_true", help="Use the plain rules only.")

    def handle(self, *args, day, force, no_llm, dry_run=False, **options):
        use_llm = not no_llm
        if use_llm and not llm.llm_configured():
            self.stdout.write("No LLM key configured: using the plain rules.")
        if day:
            try:
                days = [date_cls.fromisoformat(day)]
            except ValueError:
                raise CommandError("Use YYYY-MM-DD.")
        else:
            days = settlement.unsettled_days()
        if not days:
            self.stdout.write("Nothing to score.")
            return
        if dry_run:
            for when in days:
                self._dry_run(when, use_llm)
            return
        for when in days:
            result = settlement.settle_day(when, use_llm=use_llm, force=force)
            if result is None:
                self.stdout.write(f"{when}: skipped (not finished yet, or already scored; use --force)")
            else:
                self.stdout.write(self.style.SUCCESS(f"{when}: scored {result.players} player(s) using {result.method}."))

    def _dry_run(self, day, use_llm):
        from game.models import Question

        self.stdout.write(self.style.MIGRATE_HEADING(f"{day} (nothing is saved)"))
        for question in Question.objects.filter(date=day).prefetch_related("answers").order_by("position"):
            counts, tiers, method = settlement._plan_question(question, use_llm)
            self.stdout.write(f"\nQ{question.position}: {question.prompt}  [{'AI' if method == 'llm' else 'plain rules'}]")
            answers = {a.pk: a for a in question.answers.all()}
            if not counts:
                self.stdout.write("  nobody gave a valid answer")
            for pk in sorted(counts, key=lambda k: -counts[k]):
                self.stdout.write(f"  {counts[pk]:>4} players  tier {tiers.get(pk)}  {answers[pk].text}")
