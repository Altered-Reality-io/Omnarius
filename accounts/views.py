import hmac
import logging
import time

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.views import LoginView, PasswordChangeView
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import linebreaks
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters

from . import duo, throttle, twofactor
from .decorators import tech_required
from .forms import LoginForm
from .middleware import mark_verified
from .models import TwoFactor, User

log = logging.getLogger(__name__)
PENDING = "2fa_pending"  # password checked, waiting for the code
PENDING_SECONDS = 300

PROFILE_FIELDS = {"display_name": 255, "first_name": 150, "last_name": 150, "office_phone": 64, "cell_phone": 64}


@tech_required
def my_settings(request):
    """Personal settings: profile, email signature, password and theme."""
    user = request.user
    if request.method == "POST":
        for field, limit in PROFILE_FIELDS.items():
            setattr(user, field, request.POST.get(field, "").strip()[:limit])
        user.email_signature = request.POST.get("signature", "").strip()[:2000]
        user.save(update_fields=[*PROFILE_FIELDS, "email_signature"])
        messages.success(request, "Settings saved.")
        return redirect("settings")
    return render(request, "accounts/settings.html", {
        "nav": "settings", "preview": linebreaks(user.signature, autoescape=True),
        "two_factor_on": twofactor.enrolled(user),
    })


class PasswordChange(PasswordChangeView):
    """Django's, keeping this browser's two-factor check: the new password changes the
    fingerprint the session was verified with (other browsers are signed out)."""

    def form_valid(self, form):
        response = super().form_valid(form)
        mark_verified(self.request, self.request.user)
        return response


class SignInView(LoginView):
    """The password; then, for someone with two-factor on, the code (login_code)."""

    authentication_form = LoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        user = form.get_user()
        if not twofactor.needs_step(user):
            return super().form_valid(form)
        self.request.session.cycle_key()
        self.request.session[PENDING] = {"user": user.pk, "backend": user.backend, "at": time.time(),
                                         "next": self.get_success_url(), "gen": twofactor.generation(user)}
        return redirect("login_code")


def _pending(request):
    """(the pending sign-in, its user), or (None, None) when there's none or it ran out."""
    pending = request.session.get(PENDING)
    user = User.objects.filter(pk=pending["user"], is_active=True).first() if pending else None
    # A reset or a new password since the password step ends it: sign in again.
    if user is None or time.time() - pending["at"] > PENDING_SECONDS \
            or not hmac.compare_digest(str(pending.get("gen", "")), twofactor.generation(user)):
        request.session.pop(PENDING, None)
        return None, None
    return pending, user


def _signed_in(request, user, pending):
    request.session.pop(PENDING, None)
    login(request, user, backend=pending["backend"])
    mark_verified(request, user)
    throttle.code_succeeded(user)
    target = pending.get("next") or "/"
    if not url_has_allowed_host_and_scheme(target, {request.get_host()}, request.is_secure()):
        target = "/"
    return redirect(target)


def _again(request):
    messages.info(request, "Sign in again.")
    return redirect("login")


@never_cache
@sensitive_post_parameters("code")
def login_code(request):
    """The second step: Duo (when it's set up and the person needs two-factor), and/or a
    code from an authenticator app or a recovery code."""
    pending, user = _pending(request)
    if user is None:
        return _again(request)
    two_factor = TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).first()
    use_duo = twofactor.uses_duo(user)
    if two_factor is None and not use_duo:
        return _again(request)  # nothing left to check it with (can't happen with the same generation)
    error = request.session.pop("2fa_error", "")
    if request.method == "POST":
        if throttle.code_blocked(user):
            error = throttle.CODE_MESSAGE
        else:
            code = request.POST.get("code", "")
            if two_factor and twofactor.check_code(two_factor, code):
                return _signed_in(request, user, pending)
            if twofactor.use_recovery_code(user, code):
                left = twofactor.recovery_left(user)
                messages.warning(request, f"Signed in with a recovery code; {left} left. If your phone is lost, "
                                          "set two-factor up again in My settings.")
                return _signed_in(request, user, pending)
            throttle.code_failed(request, user)
            error = "That code didn't work. Codes change every 30 seconds; use the one showing now."
    return render(request, "registration/login_code.html", {
        "error": error, "user_name": user, "duo": use_duo, "app": two_factor is not None,
        # Straight on to Duo, unless there's a choice or something to read.
        "go_to_duo": use_duo and two_factor is None and not error and request.method == "GET",
    })


@never_cache
def login_duo_start(request):
    """To Duo. A plain page load (not a form's redirect), which the site's CSP allows."""
    pending, user = _pending(request)
    if user is None:
        return _again(request)
    if not twofactor.uses_duo(user):
        return redirect("login_code")
    try:
        url, state, nonce = duo.start(user, request.build_absolute_uri(reverse("login_duo")))
    except duo.DuoError as exc:
        log.warning("Duo sign-in for %s couldn't start: %s", user, exc)
        request.session["2fa_error"] = f"Duo can't be reached ({exc}). Use a code from your authenticator app " \
                                       "or a recovery code, or try again in a minute."
        return redirect("login_code")
    request.session[PENDING] = {**pending, "duo_state": state, "duo_nonce": nonce}
    return redirect(url)


@never_cache
def login_duo(request):
    """Back from Duo."""
    pending, user = _pending(request)
    if user is None:
        return _again(request)
    state = pending.get("duo_state") or ""
    if not state or not hmac.compare_digest(state, request.GET.get("state", "")):
        return _again(request)
    try:
        duo.finish(user, request.GET.get("duo_code", ""), request.build_absolute_uri(reverse("login_duo")),
                   pending.get("duo_nonce") or "")
    except duo.DuoError as exc:
        log.warning("Duo sign-in for %s refused: %s", user, exc)
        throttle.code_failed(request, user)
        request.session[PENDING] = {k: v for k, v in pending.items() if not k.startswith("duo_")}
        request.session["2fa_error"] = f"Duo didn't confirm it ({exc})."
        return redirect("login_code")
    return _signed_in(request, user, pending)


@tech_required
@never_cache
@sensitive_post_parameters("code")
def two_factor(request):
    """Set up, see, or turn off your own two-factor sign-in."""
    user = request.user
    current = TwoFactor.objects.filter(user=user).first()
    on = bool(current and current.confirmed_at)
    action = request.POST.get("action") if request.method == "POST" else None
    use_duo = twofactor.uses_duo(user)
    # With Duo, the app is a backup: not required, and it may be turned off.
    context = {"nav": "settings", "required": twofactor.required(user) and not use_duo, "duo": use_duo,
               "on": on, "error": ""}

    if action == "confirm" and current and not on:
        codes = twofactor.confirm(current, request.POST.get("code"))
        if codes:
            mark_verified(request, user)  # this browser; others are signed out (TwoFactorGate)
            done = request.session.pop("after_two_factor", None) or reverse("settings")
            return render(request, "accounts/two_factor_codes.html",
                          {**context, "codes": codes, "new": True, "done": done})
        context["error"] = "That code didn't work. Check the phone's clock, and use the code showing now."
    elif action in ("codes", "off") and on:
        code = request.POST.get("code")
        if throttle.code_blocked(user):
            context["error"] = throttle.CODE_MESSAGE
        elif not twofactor.check_code(current, code) and not (action == "off" and twofactor.use_recovery_code(user, code)):
            throttle.code_failed(request, user)
            context["error"] = "That code didn't work."
        elif action == "codes":
            throttle.code_succeeded(user)
            return render(request, "accounts/two_factor_codes.html",
                          {**context, "codes": twofactor.new_recovery_codes(user)})
        elif context["required"]:
            context["error"] = "Two-factor sign-in is required for you; it can't be turned off."
        else:
            throttle.code_succeeded(user)
            twofactor.turn_off(user)
            mark_verified(request, user)  # this browser just gave the code; others are signed out
            messages.success(request, "Two-factor sign-in is off.")
            return redirect("settings")

    if on:
        context.update(since=current.confirmed_at, left=twofactor.recovery_left(user))
    else:
        if current is None or action is None:
            current = twofactor.start(user)  # a fresh secret each time the page is opened
        uri = twofactor.setup_uri(current)
        secret = twofactor.secret_of(current)
        context.update(qr=twofactor.qr_svg(uri), uri=uri, secret_raw=secret,
                       secret=" ".join(secret[i:i + 4] for i in range(0, len(secret), 4)))
    return render(request, "accounts/two_factor.html", context)
