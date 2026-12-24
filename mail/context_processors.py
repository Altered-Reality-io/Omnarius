def mail(request):
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and getattr(user, "is_tech", False)):
        return {}
    from .models import MailMessage
    return {"mail_triage": MailMessage.objects.filter(state=MailMessage.State.PENDING).count()}
