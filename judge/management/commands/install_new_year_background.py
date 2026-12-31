from pathlib import Path

from django.core.files import File
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError

from judge.models import Background
from judge.utils.theme import (
    NEW_YEAR,
    SAMPLE_BACKGROUNDS_PREFIX,
    SEASONS,
    seasonal_url,
)


class Command(BaseCommand):
    help = "Install the bundled New Year sample without scanning other media or changing selections."

    def handle(self, **options):
        filename = SEASONS["new_year"][0]
        source = Path(__file__).resolve().parents[2] / "seasonal" / filename
        path = f"{SAMPLE_BACKGROUNDS_PREFIX}/{filename}"
        if not source.is_file():
            raise CommandError(f"Missing bundled wallpaper: {filename}")
        row = Background.objects.filter(image=path).first()
        if row and (row.owner_id is not None or row.image.name != path):
            raise CommandError("The wallpaper path is already in use.")
        if default_storage.exists(path):
            with default_storage.open(path, "rb") as stored:
                if stored.read(source.stat().st_size + 1) != source.read_bytes():
                    raise CommandError(
                        "Different wallpaper already stored at this path."
                    )
        else:
            with source.open("rb") as image:
                saved = default_storage.save(path, File(image))
            if saved != path:
                raise CommandError(f"Storage returned an unexpected path: {saved}")
        _, created = Background.objects.get_or_create(
            image=path,
            defaults={
                "size": source.stat().st_size,
                "name": f"Happy New Year {NEW_YEAR}",
            },
        )
        seasonal_url.dirty(path)
        self.stdout.write(
            "Sample installed." if created else "Sample already installed."
        )
