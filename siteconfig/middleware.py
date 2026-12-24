from . import conf


class SettingsOnce:
    """Read the saved settings once per request, not once per value."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with conf.cached():
            return self.get_response(request)


class FirstRun:
    """While the first-run wizard is open, send visitors who aren't signed in to it. Agents
    and static files are left alone. Costs one query for those visitors only."""

    EXEMPT = ("/setup/", "/static/", "/api/", "/dataloader/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith(self.EXEMPT) and not request.user.is_authenticated:
            from django.shortcuts import redirect

            from .setup import is_open
            if is_open():
                return redirect("first_run")
        return self.get_response(request)
