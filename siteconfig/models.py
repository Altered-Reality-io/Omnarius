from django.conf import settings
from django.db import models


class Option(models.Model):
    """One setting changed on the Settings page or in the first-run wizard. Settings set
    in the server environment (.env) always win over these; see siteconfig/conf.py.
    Secrets are stored encrypted, never in plain text."""

    name = models.CharField(max_length=64, primary_key=True)
    value = models.JSONField(null=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")

    def __str__(self):
        return self.name


class SetupCode(models.Model):
    """The one-time code for the first-run wizard (one row at most). Made at startup only
    while there's no admin (manage.py setup_code, run by the container), printed to the
    server log, and stored here only as a hash. Gone once setup is done."""

    code_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField()
    tries = models.PositiveIntegerField(default=0)
