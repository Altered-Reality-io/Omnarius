from django.contrib.auth import logout
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import redirect

from . import twofactor

VERIFIED = "2fa_verified"  # twofactor.generation() when the code was given (or setup finished)


def mark_verified(request, user):
    request.session[VERIFIED] = twofactor.generation(user)


class TwoFactorGate:
    """Signed in without the code, while two-factor is on for that person (another browser
    from before they turned it on, a sign-in some other way), or verified before their
    password or two-factor changed: signed out. Required and not set up yet: sent to set it
    up. A couple of small queries per request."""

    SKIP = ("/static/", "/api/", "/dataloader/")
    SETUP = ("/settings/two-factor/", "/logout/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated and not request.path.startswith(self.SKIP):
            verified = request.session.get(VERIFIED)
            # Verified once, but how this person signs in has changed since (a reset, a new
            # Duo setup): signed out, even if no factor is left to ask for.
            stale = verified is not None and verified != twofactor.generation(user)
            if stale or (twofactor.needs_step(user) and verified is None):
                logout(request)
                return redirect_to_login(request.get_full_path())
            if twofactor.required(user) and not twofactor.needs_step(user) and not request.path.startswith(self.SETUP):
                return redirect("two_factor")
        return self.get_response(request)
