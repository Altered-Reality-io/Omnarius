from django.conf import settings
from django.test.runner import DiscoverRunner


class Runner(DiscoverRunner):
    """The usual runner, with two-factor sign-in not required: most tests sign in with
    force_login and test something else. accounts/test_two_factor.py turns it on."""

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        settings.TWO_FACTOR_REQUIRED = "off"
