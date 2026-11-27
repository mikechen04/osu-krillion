"""Bulk-load questions from JSON (handy for AI-drafted question packs).

File format:
[
  {"prompt": "Name a mod you can turn on in osu!",
   "hint": "optional",
   "answers": [{"text": "Hidden", "aliases": ["HD"]}, {"text": "Hard Rock", "aliases": ["HR"]}]}
]

Answers are just an answer pool: no rarity. Questions land "waiting for review" unless --approve is given.
"""

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from game import pool
from game.models import Question


class Command(BaseCommand):
    help = "Import questions from a JSON file."

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--approve", action="store_true", help="Approve them straight away.")

    @transaction.atomic
    def handle(self, *args, path, approve, **options):
        try:
            with open(path, encoding="utf-8") as fh:
                items = json.load(fh)
        except (OSError, ValueError) as exc:
            raise CommandError(f"Can't read {path}: {exc}")

        made = 0
        for item in items:
            question = Question.objects.create(
                prompt=item["prompt"],
                hint=item.get("hint", ""),
                status=Question.Status.APPROVED if approve else Question.Status.PENDING,
                source="imported",
            )
            rows = [{"text": a["text"], "aliases": list(a.get("aliases", []))} for a in item.get("answers", [])]
            pool.save_pool(question, rows)
            made += 1
        self.stdout.write(self.style.SUCCESS(f"Imported {made} question(s)."))
