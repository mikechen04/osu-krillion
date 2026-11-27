from django.contrib import admin, messages
from django.utils import timezone
from django.utils.html import format_html

from game.models import Question

from .models import Suggestion


@admin.register(Suggestion)
class SuggestionAdmin(admin.ModelAdmin):
    """Emergency access. Suggestions are normally reviewed as questions under Staff."""

    list_display = ("short_text", "from_who", "status_label", "created_at")
    list_filter = ("status",)
    search_fields = ("text", "user__osu_username")
    ordering = ("-created_at",)
    list_per_page = 30
    actions = ["approve", "reject"]
    readonly_fields = ("user", "created_at", "reviewed_at", "created_question")

    fieldsets = (
        (
            "Suggestion",
            {
                "fields": ("status", "text", "examples"),
                "description": "Suggestions become questions in the Staff review queue.",
            },
        ),
        (
            "Staff note",
            {"fields": ("admin_note",), "classes": ("collapse",)},
        ),
        (
            "History",
            {
                "fields": ("user", "created_at", "reviewed_at", "created_question"),
                "classes": ("collapse",),
            },
        ),
    )

    @admin.display(description="Suggestion", ordering="text")
    def short_text(self, obj):
        text = obj.text
        return text if len(text) <= 80 else text[:77] + "…"

    @admin.display(description="From", ordering="user__osu_username")
    def from_who(self, obj):
        return obj.user.display_name if obj.user_id else "—"

    @admin.display(description="Status", ordering="status")
    def status_label(self, obj):
        return format_html(
            '<span class="status status--{}">{}</span>',
            obj.status,
            obj.get_status_display().lower(),
        )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user", "created_question")

    @admin.action(description="Approve → approve its question")
    def approve(self, request, queryset):
        from game import scheduling, submissions

        done = skipped = 0
        for suggestion in queryset.filter(status=Suggestion.Status.PENDING):
            question = suggestion.created_question or submissions.question_from_suggestion(suggestion)
            if question.answers.count() < scheduling.MIN_POOL:
                skipped += 1  # needs a bigger answer pool first (Staff > Edit)
                continue
            question.status = Question.Status.APPROVED
            question.save(update_fields=["status"])
            submissions.mirror_review(question, approved=True)
            done += 1
        msg = f"Approved {done}."
        if skipped:
            msg += f" {skipped} need at least {scheduling.MIN_POOL} answers first (add them under Staff)."
        self.message_user(request, msg, messages.SUCCESS if done else messages.WARNING)

    @admin.action(description="Reject")
    def reject(self, request, queryset):
        from game import submissions

        n = 0
        for suggestion in queryset.filter(status=Suggestion.Status.PENDING):
            question = suggestion.created_question
            if question is not None:
                question.status = Question.Status.REJECTED
                question.save(update_fields=["status"])
                submissions.mirror_review(question, approved=False)
            else:
                suggestion.status = Suggestion.Status.REJECTED
                suggestion.reviewed_at = timezone.now()
                suggestion.save(update_fields=["status", "reviewed_at"])
            n += 1
        self.message_user(request, f"Rejected {n}.", messages.SUCCESS)
    def save_model(self, request, obj, form, change):
        if change and "status" in form.changed_data:
            obj.reviewed_at = timezone.now()
        super().save_model(request, obj, form, change)


Suggestion._meta.verbose_name_plural = "Suggestions"
