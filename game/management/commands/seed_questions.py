"""Load the 50 starter questions (game/question_bank.py) into the review queue.

  python manage.py seed_questions              # adds them as "waiting for review"
  python manage.py seed_questions --expand     # also asks the AI to grow small answer pools
  python manage.py seed_questions --approve    # skip review (local testing)

Safe to re-run: a question whose prompt already exists is skipped.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from game import llm, pool
from game.models import Question
from game.question_bank import QUESTIONS


class Command(BaseCommand):
    help = "Add the starter question bank as pending questions."

    def add_arguments(self, parser):
        parser.add_argument("--expand", action="store_true", help="Grow pools smaller than 25 answers with the AI.")
        parser.add_argument("--approve", action="store_true", help="Mark them approved instead of pending.")

    def handle(self, *args, expand, approve, **options):
        made = skipped = grown = 0
        for prompt, hint, text in QUESTIONS:
            if Question.objects.filter(prompt=prompt).exists():
                skipped += 1
                continue
            rows, _ = pool.parse_pool(text)
            if expand and len(rows) < 25 and llm.llm_configured():
                extra = llm.expand_pool(prompt, rows, want=25 - len(rows) + 10)
                if extra:
                    rows, added = pool.merge_rows(rows, extra)
                    grown += bool(added)
            with transaction.atomic():
                question = Question.objects.create(
                    prompt=prompt,
                    hint=hint,
                    status=Question.Status.APPROVED if approve else Question.Status.PENDING,
                    source="generated",
                )
                pool.save_pool(question, rows)
            made += 1
        self.stdout.write(self.style.SUCCESS(f"Added {made} question(s), skipped {skipped}, expanded {grown} pool(s)."))
