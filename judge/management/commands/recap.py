import json
from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from django.db import transaction

from judge.models import Notification, RecapEdition
from judge.models.notification import NotificationCategory
from judge.services.recap.context import ICT
from judge.services.recap.editions import generate, hide, publish, validate


class Command(BaseCommand):
    help = "Manage annual LQDOJ recap editions. Reports contain aggregate counts only."

    def add_arguments(self, parser):
        commands = parser.add_subparsers(dest="action", required=True)
        build = commands.add_parser("generate")
        build.add_argument("--year", type=int, required=True)
        build.add_argument(
            "--cutoff",
            required=True,
            help="Exclusive ISO datetime (Vietnam time if no offset)",
        )
        for action in ("validate", "publish", "hide", "notify"):
            sub = commands.add_parser(action)
            sub.add_argument("edition", type=int)
            if action == "notify":
                sub.add_argument(
                    "--send", action="store_true", help="Send instead of previewing"
                )
            if action == "publish":
                sub.add_argument(
                    "--replace", type=int, help="Expected current live edition ID"
                )

    def handle(self, *args, **options):
        action = options["action"]
        try:
            if action == "generate":
                cutoff = datetime.fromisoformat(options["cutoff"])
                if cutoff.tzinfo is None:
                    cutoff = cutoff.replace(tzinfo=ICT)
                report = generate(options["year"], cutoff)
            elif action == "notify":
                report = self.notify(options["edition"], options["send"])
            else:
                edition = RecapEdition.objects.get(pk=options["edition"])
                if action == "publish":
                    report = publish(edition, options["replace"])
                elif action == "hide":
                    hide(edition)
                    report = {"edition": edition.pk}
                else:
                    report = validate(edition)
        except (ValueError, RecapEdition.DoesNotExist) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps({"action": action, **report}, sort_keys=True))

    @transaction.atomic
    def notify(self, edition_id, send):
        # Serialize sends against publication and other senders. A replacement
        # edition must not reset an existing notification's read state.
        edition = RecapEdition.objects.select_for_update().get(
            pk=edition_id, is_live=True, is_ready=True, year=2026
        )
        notified = Notification.objects.filter(
            category=NotificationCategory.RECAP, extra_data__year=edition.year
        ).values("owner_id")
        recipients = list(
            edition.recapsnapshot_set.filter(profile__user__is_active=True)
            .exclude(profile_id__in=notified)
            .order_by("profile_id")
            .values_list("profile_id", flat=True)
        )
        if send:
            for start in range(0, len(recipients), 500):
                Notification.objects.bulk_create_notifications(
                    recipients[start : start + 500],
                    NotificationCategory.RECAP,
                    extra_data={"year": edition.year},
                    deduplicate=False,
                )
        return {
            "edition": edition.pk,
            "recipients": len(recipients),
            "dry_run": not send,
        }
