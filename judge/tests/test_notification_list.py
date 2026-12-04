from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from judge.models import Language, Notification, Profile
from judge.models.notification import NotificationCategory


@override_settings(LANGUAGE_CODE="en")
class NotificationListTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python3",
                "template": "",
            },
        )
        user = User.objects.create_user("notification_user", password="pw")
        cls.profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": language}
        )

        for _ in range(3):
            Notification.objects.create_notification(
                owner=cls.profile,
                category=NotificationCategory.COMMENT,
                deduplicate=False,
            )
        for _ in range(2):
            Notification.objects.create_notification(
                owner=cls.profile,
                category=NotificationCategory.MENTION,
                deduplicate=False,
            )
        Notification.objects.create(
            owner=cls.profile,
            category=NotificationCategory.PROBLEM,
            is_read=True,
        )

    def test_categories_show_unseen_counts_sorted_descending(self):
        self.client.force_login(self.profile.user)
        response = self.client.get("/notifications/")

        self.assertEqual(response.status_code, 200)
        categories = response.context["notification_categories"]
        self.assertEqual(len(categories), len(NotificationCategory.choices))
        rendered_categories = [
            (value, str(label), count) for value, label, count in categories
        ]
        self.assertEqual(
            rendered_categories[:2],
            [
                (NotificationCategory.COMMENT, "You have a new comment", 3),
                (NotificationCategory.MENTION, "Mentioned you", 2),
            ],
        )
        counts = {value: count for value, _label, count in categories}
        self.assertEqual(counts[NotificationCategory.PROBLEM], 0)
        self.assertEqual(response.context["unread_notifications"], 5)
        self.assertEqual(response.context["total_notifications"], 6)
        self.assertContains(response, "You have a new comment (3)")
        self.assertContains(response, "Mentioned you (2)")
        self.assertContains(response, "Problem (0)")

    def test_filters_apply_across_pagination_and_unknown_author_is_empty(self):
        Notification.objects.bulk_create(
            [
                Notification(
                    owner=self.profile,
                    author=self.profile,
                    category=NotificationCategory.COMMENT,
                    html_link="A filtered notification",
                )
                for _ in range(51)
            ]
        )
        self.client.force_login(self.profile.user)
        inbox = reverse("notification")
        filters = {
            "category": "comment",
            "status": "unread",
            "author": self.profile.username,
            "search": "filtered",
        }
        response = self.client.get(inbox, filters)
        self.assertContains(response, "search=filtered&amp;page=2")
        self.assertEqual(len(response.context["notifications"]), 50)
        second_page = self.client.get(inbox, {**filters, "page": 2})
        self.assertEqual(len(second_page.context["notifications"]), 1)
        self.assertContains(second_page, "search=filtered")

        missing = self.client.get(inbox, {"author": "missing_author"})
        self.assertFalse(missing.context["notifications"])
        self.assertNotContains(missing, 'id="mark-page-read"')

    def test_mark_page_updates_only_submitted_unread_notifications(self):
        self.client.force_login(self.profile.user)
        inbox = reverse("notification")
        filters = {"category": "mention", "status": "unread"}
        response = self.client.get(inbox, filters)
        self.assertContains(response, 'id="mark-page-read"')
        ids = [notification.pk for notification in response.context["notifications"]]
        self.assertEqual(len(ids), 2)

        updated = self.client.post(
            reverse("notification_mark_read"), {"notification_ids[]": ids}
        )
        self.assertEqual(updated.json()["marked_count"], 2)
        self.assertEqual(updated.json()["new_unread_count"], 3)
        remaining = self.client.get(inbox, filters)
        self.assertFalse(remaining.context["notifications"])
        self.assertNotContains(remaining, 'id="mark-page-read"')

    def test_mark_all_clears_the_entire_owned_inbox(self):
        other_user = User.objects.create_user("other_notification_owner")
        other_profile, _ = Profile.objects.get_or_create(
            user=other_user, defaults={"language": self.profile.language}
        )
        other = Notification.objects.create(owner=other_profile, category="comment")
        self.client.force_login(self.profile.user)
        inbox = reverse("notification")
        filtered = self.client.get(inbox, {"author": "missing_author"})
        self.assertNotContains(filtered, 'id="mark-page-read"')
        self.assertContains(filtered, 'id="mark-all-read"')

        endpoint = reverse("notification_mark_read")
        ambiguous = self.client.post(
            endpoint, {"scope": "all", "notification_ids[]": [other.pk]}
        )
        self.assertEqual(ambiguous.status_code, 400)
        result = self.client.post(endpoint, {"scope": "all"})
        self.assertEqual(result.json()["marked_count"], 5)
        self.assertEqual(result.json()["new_unread_count"], 0)
        self.assertFalse(
            Notification.objects.filter(owner=self.profile, is_read=False).exists()
        )
        other.refresh_from_db()
        self.assertFalse(other.is_read)
