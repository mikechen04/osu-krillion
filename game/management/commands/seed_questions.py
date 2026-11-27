"""Load the 50 starter questions (game/question_bank.py) into the review queue.

  python manage.py seed_questions              # adds them as "waiting for review"
  python manage.py seed_questions --expand     # also asks the AI to grow small answer pools
  python manage.py seed_questions --approve    # skip review (local testing)
  python manage.py seed_questions --refresh    # add any answers the bank has that existing questions lack

--refresh only ever adds answers (and spellings). Nothing a moderator wrote or removed from play is lost.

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
        parser.add_argument("--refresh", action="store_true", help="Add new bank answers to questions that already exist.")

    def handle(self, *args, expand, approve, refresh=False, **options):
        made = skipped = grown = topped_up = 0
        for prompt, hint, text in QUESTIONS:
            existing = Question.objects.filter(prompt=prompt).first()
            if existing is not None:
                if refresh:
                    have, _ = pool.parse_pool(pool.pool_text(existing))
                    bank, _ = pool.parse_pool(text)
                    merged, added = pool.merge_rows(have, bank)
                    if added:
                        with transaction.atomic():
                            pool.save_pool(existing, merged)
                        topped_up += 1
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
        extra = f", added answers to {topped_up}" if refresh else ""
        self.stdout.write(self.style.SUCCESS(f"Added {made} question(s), skipped {skipped}, expanded {grown} pool(s){extra}."))
