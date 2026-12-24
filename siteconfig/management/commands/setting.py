import getpass

from django.core.management.base import BaseCommand, CommandError

from siteconfig import conf

WHERE = {conf.ENV: "server env", conf.SAVED: "saved", conf.DEFAULT: "default"}


def shown(name, value):
    if conf.SPECS[name].secret:
        return "(set)" if value else "(not set)"
    if isinstance(value, list):
        return ", ".join(value) or "(none)"
    return repr(value) if value == "" else str(value)


class Command(BaseCommand):
    help = ("List, set or clear the settings on the admin Settings page, from the server. The only way "
            "to change a set-once setting (the internal mail domain). Settings in the server environment "
            "(.env) can't be set here; change them there.")

    def add_arguments(self, parser):
        parser.add_argument("name", nargs="?", help="e.g. mail_internal_domain")
        parser.add_argument("value", nargs="?", help='the new value; "-" to type it at a prompt (secrets)')
        parser.add_argument("--clear", action="store_true", help="back to the default")

    def handle(self, *args, name=None, value=None, clear=False, **options):
        if not name:
            for key in conf.SPECS:
                current, where = conf.resolve(key)
                lock = "  [locked]" if where == conf.ENV else ""
                self.stdout.write(f"{key.lower():34} {WHERE[where]:10} {shown(key, current)}{lock}")
            return
        key = name.upper()
        if key not in conf.SPECS:
            raise CommandError(f"no setting called {name}; run `manage.py setting` for the list")
        if clear:
            if conf.from_env(key):
                raise CommandError(f"{key.lower()} is set in the server environment ({conf.env_name(key)})")
            conf.clear(key)
        elif value is None:
            current, where = conf.resolve(key)
            self.stdout.write(f"{key.lower()} = {shown(key, current)} ({WHERE[where]})")
            return
        else:
            if value == "-":
                value = getpass.getpass(f"{key.lower()}: ")
            try:
                conf.save(key, value, allow_once=True)
            except (conf.Locked, ValueError) as exc:
                raise CommandError(str(exc))
        current, where = conf.resolve(key)
        self.stdout.write(f"{key.lower()} = {shown(key, current)} ({WHERE[where]})")
