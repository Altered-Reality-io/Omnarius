from django.conf import settings
from django.db import models


class SavedReport(models.Model):
    """A report built in the custom report builder. `spec` is what the builder
    edits: {source, match, filters: [{field, op, value, value2}], columns, sort, desc}.
    reports/custom.py is the only thing that interprets it."""

    name = models.CharField(max_length=120)
    description = models.CharField(max_length=255, blank=True)
    spec = models.JSONField(default=dict)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name
