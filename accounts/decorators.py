from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied


def tech_required(view):
    """Logged in *and* a tech/admin. End users get the portal, never these views."""

    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_tech:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


def admin_required(view):
    """Logged in *and* an admin (see User.is_admin). Techs get 403."""

    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_admin:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


def can_change(user, owner):
    """Whoever made it, or an admin, may change or delete a shared thing (a saved report, a
    schedule, a file on an asset). Others may use it. Rows with no maker: admins only."""
    return user.is_admin or (owner is not None and owner == user)


def owner_or_admin(user, owner):
    if not can_change(user, owner):
        raise PermissionDenied
