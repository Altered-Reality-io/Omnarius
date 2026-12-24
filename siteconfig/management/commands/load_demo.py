"""Fill an empty install with a made-up clinic (siteconfig/demo.py), to try Omnarius out.

    docker compose exec app python manage.py load_demo

Refuses to touch an install that has any tickets or assets. With no admin yet it makes
one ("admin", password printed once) and closes the setup page; otherwise the first admin
shows up as one of the clinic's techs. With no BitLocker vault yet it makes one (passphrase and
recovery code printed once) and puts the demo PCs' recovery keys in it."""

import secrets

from django.core.management.base import BaseCommand, CommandError

from accounts.models import User
from siteconfig import demo
from siteconfig.models import SetupCode


class Command(BaseCommand):
    help = "Load a made-up organisation into an empty install, for trying it out"

    def handle(self, *args, **options):
        if not demo.is_empty():
            raise CommandError("This install already has tickets or assets. The demo only loads into an empty "
                               "one, so it can never mix with real data.")
        admin = User.objects.filter(role=User.Role.ADMIN, is_active=True).order_by("pk").first()
        password = None
        if admin is None:
            password = secrets.token_urlsafe(12)
            admin = User.objects.create_user("admin", email=f"admin@{demo.DOMAIN}", first_name="Demo",
                                             last_name="Admin", display_name="Demo Admin", role=User.Role.ADMIN,
                                             is_staff=True, password=password)
            SetupCode.objects.all().delete()  # the setup page is done with
        summary = demo.load(admin=admin)
        self.stdout.write(self.style.SUCCESS(
            f"Loaded {demo.ORG}: {summary['people']} people, {summary['techs']} techs, {summary['assets']} assets, "
            f"{summary['tickets']} tickets, {summary['licenses']} licenses, {summary['agents']} agents."))
        if summary["vault_passphrase"]:
            self.stdout.write(f"BitLocker vault passphrase: {summary['vault_passphrase']}  recovery code: "
                              f"{summary['vault_code']} (shown once). The demo's PCs have keys in it to reveal.")
        if password:
            self.stdout.write(f"Sign in as admin / {password} (shown once). Admins set up two-factor sign-in "
                              "at first sign-in unless Settings says otherwise.")
        else:
            self.stdout.write(f"Sign in as {admin.username}, as before.")
