from .services import pending_count


def agents(request):
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and getattr(user, "is_tech", False)):
        return {}
    return {"agents_pending": pending_count()}
