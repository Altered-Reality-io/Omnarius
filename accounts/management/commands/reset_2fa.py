from django.core.management.base import BaseCommand, CommandError

from accounts import twofactor
from accounts.models import User


class Command(BaseCommand):
    help = ("Turn off someone's two-factor sign-in (a lost phone, and no admin who can sign in to reset it). "
            "If it's required for them they set it up again after their password.")

    def add_arguments(self, parser):
        parser.add_argument("username")

    def handle(self, username, **options):
        user = User.objects.filter(username__iexact=username).first()
        if user is None:
            raise CommandError(f"No user {username!r}.")
        twofactor.turn_off(user)
        self.stdout.write(f"Two-factor sign-in reset for {user.get_username()}.")
