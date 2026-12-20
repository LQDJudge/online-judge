import os
from collections import Counter

from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.utils.translation import gettext as _

from judge.models import Background, Profile
from judge.utils.theme import (
    CHRISTMAS_BACKGROUND,
    SAMPLE_BACKGROUNDS_PREFIX,
    christmas_url,
    is_legacy_background,
)


class Command(BaseCommand):
    help = "Index existing backgrounds before enabling gallery writes. Never changes originals."

    def handle(self, **options):
        prefix = SAMPLE_BACKGROUNDS_PREFIX + "/"
        personal = dict(
            Profile.objects.exclude(background_image__isnull=True)
            .exclude(background_image="")
            .exclude(background_image__startswith=prefix)
            .values_list("pk", "background_image")
        )
        if any(n > 1 for n in Counter(personal.values()).values()):
            raise CommandError(
                "Multiple owners share a personal file. Review before import."
            )
        paths = {path: owner for owner, path in personal.items()}
        try:
            _directories, samples = default_storage.listdir(SAMPLE_BACKGROUNDS_PREFIX)
        except FileNotFoundError:
            samples = []
        paths.update(
            {
                prefix + name: None
                for name in samples
                if name.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif"))
            }
        )
        existing = dict(Background.objects.values_list("image", "owner_id"))
        rows = []
        for path, owner in paths.items():
            if path in existing:
                if existing[path] != owner:
                    raise CommandError(f"Conflicting ownership for {path}")
                continue
            if owner is not None and not is_legacy_background(path, owner):
                self.stderr.write(
                    f"Unverified ownership, selection left unchanged: {path}"
                )
                continue
            name = (
                os.path.splitext(os.path.basename(path))[0]
                .replace("_", " ")
                .replace("-", " ")
            )
            try:
                size = default_storage.size(path)
            except FileNotFoundError:
                self.stderr.write(f"Missing image, selection left unchanged: {path}")
                continue
            rows.append(
                Background(
                    image=path,
                    owner_id=owner,
                    size=size,
                    name=_("My background") if owner else name.title()[:100],
                )
            )
        Background.objects.bulk_create(rows, batch_size=500)
        if CHRISTMAS_BACKGROUND:
            christmas_url.dirty(CHRISTMAS_BACKGROUND)
        self.stdout.write(f"Indexed {len(rows)} backgrounds.")
