from django.core.management.base import BaseCommand

from siteconfig import setup
from siteconfig.models import SetupCode


class Command(BaseCommand):
    help = ("First run: while there's no admin, print a one-time code for /setup/ (a new one each time; "
            "the old one stops working). Once there is an admin, does nothing. The container runs it at start.")

    def handle(self, *args, **options):
        if setup.admin_exists():
            SetupCode.objects.all().delete()
            return
        code = setup.new_code()
        line = "=" * 64
        self.stdout.write(f"\n{line}\n"
                          f"  Omnarius isn't set up yet. Open /setup/ on this server and enter:\n\n"
                          f"      {code}\n\n"
                          f"  It works for {int(setup.LIFETIME.total_seconds() // 3600)} hours, until setup is done, or until "
                          f"a new code is made.\n"
                          f"{line}\n")
