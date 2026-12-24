from django.contrib.auth.forms import AuthenticationForm

from .throttle import ThrottledFormMixin


class LoginForm(ThrottledFormMixin, AuthenticationForm):
    pass

