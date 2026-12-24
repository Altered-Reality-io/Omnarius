"""Remove uploaded files whose rows are gone.

  manage.py cleanup_media                    the queue of deleted files (backup.sh runs this
                                             after each backup)
  manage.py cleanup_media --orphans          also list files no row points at, e.g. left by
                                             an import that failed
  manage.py cleanup_media --orphans --delete and remove them
"""
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand

from inventory.models import DeviceFile
from tickets.models import Attachment, DeletedFile

FOLDERS = ("attachments", "device-files")


def referenced():
    return set(Attachment.objects.values_list("file", flat=True)) | set(
        DeviceFile.objects.values_list("file", flat=True))


def walk(folder):
    try:
        dirs, files = default_storage.listdir(folder)
    except FileNotFoundError:
        return
    for f in files:
        yield f"{folder}/{f}"
    for d in dirs:
        yield from walk(f"{folder}/{d}")


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("--orphans", action="store_true")
        parser.add_argument("--delete", action="store_true", help="with --orphans: remove them")

    def handle(self, *args, orphans=False, delete=False, **opts):
        used = referenced()
        removed = 0
        for item in DeletedFile.objects.all():
            # A restore can bring a row back; never remove a file something points at.
            if item.name not in used and default_storage.exists(item.name):
                default_storage.delete(item.name)
                removed += 1
            item.delete()
        self.stdout.write(f"deleted files removed: {removed}")

        if orphans:
            found = [name for folder in FOLDERS for name in walk(folder) if name not in used]
            for name in found:
                self.stdout.write(f"  orphan: {name}")
                if delete:
                    default_storage.delete(name)
            self.stdout.write(f"orphans: {len(found)}" + (" (removed)" if delete and found else
                                                       " (add --delete to remove)" if found else ""))
