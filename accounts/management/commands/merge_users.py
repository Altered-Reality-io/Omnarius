"""Fold one account into another: every ticket, comment, device, file and
watch moves to the target, then the source is deleted. Its Spiceworks id is
kept as an alias so re-running the importer doesn't bring it back."""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import SpiceworksAlias, User


class Command(BaseCommand):
    help = "Merge SOURCE user into TARGET user (by username or email)"

    def add_arguments(self, parser):
        parser.add_argument("source")
        parser.add_argument("target")
        parser.add_argument("--dry-run", action="store_true")

    def find(self, text):
        user = User.objects.filter(username=text).first() or User.objects.filter(email__iexact=text).first()
        if not user:
            raise CommandError(f"no user {text!r}")
        return user

    @transaction.atomic
    def handle(self, source, target, dry_run, **opts):
        src, dst = self.find(source), self.find(target)
        if src == dst:
            raise CommandError("source and target are the same account")
        moved = {}
        # Every FK that points at User, discovered from the model graph so
        # new relations get merged too.
        for rel in User._meta.related_objects:
            if rel.related_model is SpiceworksAlias:
                continue
            if rel.many_to_many:
                for obj in rel.related_model.objects.filter(**{rel.field.name: src}):
                    getattr(obj, rel.field.name).remove(src)
                    getattr(obj, rel.field.name).add(dst)
                    moved[rel.related_model.__name__ + "." + rel.field.name] = moved.get(rel.related_model.__name__ + "." + rel.field.name, 0) + 1
            elif rel.one_to_many:
                n = rel.related_model.objects.filter(**{rel.field.name: src}).update(**{rel.field.name: dst})
                if n:
                    moved[f"{rel.related_model.__name__}.{rel.field.name}"] = n
        if src.spiceworks_id:
            SpiceworksAlias.objects.update_or_create(
                spiceworks_id=src.spiceworks_id, defaults={"user": dst, "note": f"merged from {src.email or src.username}"},
            )
        SpiceworksAlias.objects.filter(user=src).update(user=dst)
        label = f"{src} <{src.email}>"
        src.delete()
        for key, n in sorted(moved.items()):
            self.stdout.write(f"  {key:<32} {n}")
        if dry_run:
            transaction.set_rollback(True)
            self.stdout.write(self.style.WARNING(f"Dry run: would merge {label} into {dst}"))
        else:
            self.stdout.write(self.style.SUCCESS(f"Merged {label} into {dst}"))
