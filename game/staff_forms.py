"""The one staff form: a question and its answer pool."""

from __future__ import annotations

from django import forms

from . import pool
from .scheduling import MIN_POOL


class QuestionForm(forms.Form):
    prompt = forms.CharField(
        max_length=300,
        min_length=8,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Name a mod you can turn on in osu!"}),
    )
    hint = forms.CharField(
        required=False,
        max_length=200,
        widget=forms.TextInput(attrs={"placeholder": "Optional tip under the question"}),
    )
    pool = forms.CharField(
        required=False,
        max_length=30000,
        widget=forms.Textarea(
            attrs={
                "rows": 16,
                "spellcheck": "false",
                "placeholder": "Hidden | HD\nHard Rock | HR\nDouble Time | DT, nightcore mod\nFlashlight",
            }
        ),
    )

    def clean_prompt(self):
        return " ".join(self.cleaned_data["prompt"].split())

    def clean(self):
        cleaned = super().clean()
        rows, warnings = pool.parse_pool(cleaned.get("pool", ""))
        cleaned["rows"], cleaned["warnings"] = rows, warnings
        return cleaned

    def require_pool(self) -> bool:
        """Approving needs a real pool. Returns False (and adds an error) if it is too small."""
        if len(self.cleaned_data.get("rows", [])) < MIN_POOL:
            self.add_error("pool", f"Add at least {MIN_POOL} answers before approving. A bigger pool is better.")
            return False
        return True
