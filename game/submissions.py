"""Player suggestions become pending questions in the same review queue as everything else."""

from django.db import transaction

from . import llm, pool
from .models import Question


@transaction.atomic
def question_from_suggestion(suggestion) -> Question:
    lines = []
    for line in suggestion.example_list():
        text, _ = llm.parse_example_line(line)  # players may still add a rarity word; it is ignored
        if text:
            lines.append(text)
    rows, _ = pool.parse_pool("\n".join(lines))
    question = Question.objects.create(
        prompt=suggestion.text,
        status=Question.Status.PENDING,
        source="player",
        submitted_by=suggestion.user,
        notes=f"From player suggestion #{suggestion.pk}",
    )
    pool.save_pool(question, rows)
    suggestion.created_question = question
    suggestion.save(update_fields=["created_question"])
    return question


def sync_pending_suggestions() -> int:
    """Turn any suggestion that has no question yet (e.g. made before the queue was merged) into one."""
    from core.models import Suggestion

    made = 0
    for suggestion in Suggestion.objects.filter(status=Suggestion.Status.PENDING, created_question__isnull=True):
        question_from_suggestion(suggestion)
        made += 1
    return made


def mirror_review(question: Question, approved: bool) -> None:
    """Keep the player's own "my suggestions" list in step with what staff decided."""
    from django.utils import timezone

    from core.models import Suggestion

    Suggestion.objects.filter(created_question=question).update(
        status=Suggestion.Status.APPROVED if approved else Suggestion.Status.REJECTED,
        reviewed_at=timezone.now(),
    )
