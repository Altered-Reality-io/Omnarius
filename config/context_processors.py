from . import version


def app_version(request):
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and getattr(user, "is_tech", False)):
        return {}  # the version and the org's settings are for IT staff
    from siteconfig import conf
    from django.conf import settings
    # DEBUG is on only on a dev machine; the tag keeps dev and prod tabs from being mixed up.
    context = {"app_version": version.status(), "org_name": conf.ORG_NAME, "dev": settings.DEBUG}
    if user.is_admin:
        from . import backups
        context["backup"] = backups.status()
    return context
