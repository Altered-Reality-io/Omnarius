from django import forms

from .models import RecurringTicket


class RecurringForm(forms.ModelForm):
    class Meta:
        model = RecurringTicket
        fields = ["summary", "description", "category", "priority", "assignee", "every", "unit", "starts_on",
                  "per_asset", "skip_if_open", "enabled"]
        labels = {"summary": "Ticket summary", "starts_on": "First one on", "assignee": "Assign to",
                  "every": "Every"}
        widgets = {
            "starts_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "description": forms.Textarea(attrs={"rows": 4, "placeholder": "What to do, step by step"}),
            "summary": forms.TextInput(attrs={"placeholder": "Check the UPS battery and run a self-test"}),
            "every": forms.NumberInput(attrs={"min": 1, "max": 365}),
        }

    def __init__(self, *args, techs=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["assignee"].queryset = techs
        self.fields["assignee"].empty_label = "Nobody (Unassigned queue)"
        self.fields["category"].empty_label = "No category"

    def clean_starts_on(self):
        from datetime import timedelta
        from django.utils import timezone
        starts_on = self.cleaned_data["starts_on"]
        if self.instance.pk and starts_on == self.instance.starts_on:
            return starts_on  # an old schedule can still be edited without moving its start
        today = timezone.localdate()
        if not today - timedelta(days=3653) <= starts_on <= today + timedelta(days=3653):
            raise forms.ValidationError("Pick a date within 10 years of today.")
        return starts_on

    def clean_every(self):
        every = self.cleaned_data["every"]
        if not 1 <= every <= 365:
            raise forms.ValidationError("Between 1 and 365.")
        return every
