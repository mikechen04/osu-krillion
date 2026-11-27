"""Django admin: emergency access only. Day-to-day work happens in /staff/."""

from django import forms
from django.contrib import admin
from django.db import models

from .models import AcceptedAnswer, DayResult, Question

AcceptedAnswer._meta.get_field("text").verbose_name = "Answer"
AcceptedAnswer._meta.get_field("aliases").verbose_name = "Also accept (one per line)"


class AcceptedAnswerInline(admin.TabularInline):
    model = AcceptedAnswer
    extra = 2
    verbose_name_plural = "Answer pool"
    fields = ("text", "aliases", "plays", "final_tier")
    readonly_fields = ("plays", "final_tier")
    formfield_overrides = {models.TextField: {"widget": forms.Textarea(attrs={"rows": 2, "cols": 24})}}


@admin.register(Question)
class QuestionAdmin(admin.ModelAdmin):
    list_display = ("short_prompt", "status", "date", "position", "source", "answer_count")
    list_filter = ("status", "source")
    search_fields = ("prompt",)
    ordering = ("-created_at",)
    list_per_page = 25
    inlines = [AcceptedAnswerInline]
    fields = ("prompt", "hint", "status", "source", "date", "position", "notes")

    @admin.display(description="Question", ordering="prompt")
    def short_prompt(self, obj):
        return obj.prompt if len(obj.prompt) <= 72 else obj.prompt[:69] + "…"

    @admin.display(description="Answers")
    def answer_count(self, obj):
        return obj.answers.count()


@admin.register(DayResult)
class DayResultAdmin(admin.ModelAdmin):
    list_display = ("date", "status", "players", "method", "settled_at")
    readonly_fields = [f.name for f in DayResult._meta.fields]

    def has_add_permission(self, request):
        return False
