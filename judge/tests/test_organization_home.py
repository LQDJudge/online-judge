from unittest.mock import patch

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from judge.models import (
    BlogPost,
    Language,
    Organization,
    OrganizationModerationLog,
    OrganizationRequest,
    Profile,
)
from judge.views.organization import OrganizationModerationLogView


class OrganizationHomeTests(TestCase):
    fixtures = ["language_small"]

    @classmethod
    def setUpTestData(cls):
        language = Language.objects.first()
        cls.admin, cls.applicant = [
            Profile.objects.get_or_create(
                user=User.objects.create_user(username=username),
                defaults={"language": language},
            )[0]
            for username in ("group_admin", "group_applicant")
        ]
        cls.group = Organization.objects.create(
            name="Private group",
            short_name="Private",
            slug="private-group",
            registrant=cls.admin,
            is_open=False,
        )
        cls.group.admins.add(cls.admin)
        cls.group_args = (cls.group.pk, cls.group.slug)
        cls.home_url = cls.group.get_absolute_url()
        cls.request_url = reverse("request_organization", args=cls.group_args)

    def setUp(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"

    def test_request_pending_links_to_existing_request_and_prevents_duplicates(self):
        self.client.force_login(self.applicant.user)
        self.assertContains(self.client.get(self.home_url), "Request to Join")

        response = self.client.post(self.request_url, {"reason": "First request"})
        requests = OrganizationRequest.objects.filter(
            organization=self.group, user=self.applicant
        )
        pending = requests.get()
        detail_url = reverse(
            "request_organization_detail", args=(*self.group_args, pending.pk)
        )
        self.assertRedirects(response, detail_url)

        home = self.client.get(self.home_url)
        self.assertContains(home, "Request pending")
        self.assertContains(home, f'href="{detail_url}"')
        self.assertNotContains(home, "Request to Join")
        self.assertRedirects(self.client.get(self.request_url), detail_url)

        retry = self.client.post(self.request_url, {"reason": "Second request"})
        self.assertRedirects(retry, detail_url)
        self.assertEqual(requests.count(), 1)
        pending.refresh_from_db()
        self.assertEqual(pending.reason, "First request")

        pending.state = "R"
        pending.save(update_fields=["state"])
        self.assertContains(self.client.get(self.home_url), "Request to Join")
        self.assertEqual(
            self.client.post(self.request_url, {"reason": "Trying again"}).status_code,
            302,
        )
        self.assertEqual(requests.filter(state="P").count(), 1)
        self.assertEqual(requests.filter(state="R").count(), 1)

        self.client.force_login(self.admin.user)
        approval_url = reverse("organization_requests_pending", args=self.group_args)
        approval = self.client.post(
            approval_url,
            {
                "form-TOTAL_FORMS": "1",
                "form-INITIAL_FORMS": "1",
                "form-0-id": requests.get(state="P").pk,
                "form-0-state": "A",
            },
        )
        self.assertRedirects(approval, approval_url)

        self.client.force_login(self.applicant.user)
        home = self.client.get(self.home_url)
        self.assertContains(home, "Joined")
        self.assertNotContains(home, "Request pending")

    def test_private_group_admin_sees_management_actions_without_join(self):
        self.client.force_login(self.admin.user)
        home = self.client.get(self.home_url)
        self.assertContains(home, "Edit group")
        self.assertNotContains(home, "Join Group")
        self.assertNotContains(home, "Request to Join")

    def test_request_details_follow_group_queue_permissions_and_scope(self):
        pending = OrganizationRequest.objects.create(
            organization=self.group,
            user=self.applicant,
            state="P",
            reason="Let me join",
        )
        detail_url = reverse(
            "request_organization_detail", args=(*self.group_args, pending.pk)
        )
        queue_url = reverse("organization_requests_pending", args=self.group_args)
        self.client.force_login(self.applicant.user)
        self.assertContains(self.client.get(detail_url), "Let me join")
        self.assertEqual(self.client.get(queue_url).status_code, 403)

        root = User.objects.create_user(
            username="group_request_root", is_superuser=True
        )
        Profile.objects.get_or_create(
            user=root, defaults={"language": self.admin.language}
        )
        self.client.force_login(root)
        queue = self.client.get(queue_url)
        self.assertContains(queue, f'href="{detail_url}"')
        self.assertNotContains(queue, "Please fix below errors")
        self.assertContains(self.client.get(detail_url), "Let me join")

        other_group = Organization.objects.create(
            name="Other group",
            short_name="Other",
            slug="other-request-group",
            registrant=self.admin,
        )
        wrong_group_url = reverse(
            "request_organization_detail",
            args=[other_group.pk, other_group.slug, pending.pk],
        )
        self.assertEqual(self.client.get(wrong_group_url).status_code, 404)

    def test_request_history_paginates_and_preserves_status_scope(self):
        OrganizationRequest.objects.bulk_create(
            [
                OrganizationRequest(
                    organization=self.group,
                    user=self.applicant,
                    state=state,
                    reason="Example request",
                )
                for state in ["A"] * 51 + ["R", "P"]
            ]
        )
        self.client.force_login(self.admin.user)
        history = self.client.get(
            reverse("organization_requests_log", args=self.group_args)
        )
        self.assertEqual(len(history.context_data["requests"]), 50)
        self.assertEqual(history.context_data["page_obj"].paginator.count, 52)
        self.assertContains(
            history,
            '<span class="organization-request-status" data-state="R">Rejected</span>',
            html=True,
        )
        approved_url = reverse("organization_requests_approved", args=self.group_args)
        approved = self.client.get(approved_url)
        self.assertContains(approved, f'href="{approved_url}?page=2"')
        second_page = self.client.get(approved_url, {"page": 2})
        self.assertEqual(
            [row.state for row in second_page.context_data["requests"]], ["A"]
        )
        self.assertContains(
            second_page,
            '<span class="organization-request-status" data-state="A">Approved</span>',
            html=True,
        )

    def test_moderation_log_action_filter_preserves_pagination(self):
        post = BlogPost.objects.create(
            title="Pending article",
            slug="pending-article",
            content="Article content",
            publish_on=timezone.now(),
        )
        post.organizations.add(self.group)
        content_type = ContentType.objects.get_for_model(BlogPost)
        long_reason = "A longer note about the moderation decision. " * 4
        OrganizationModerationLog.objects.bulk_create(
            [
                OrganizationModerationLog(
                    organization=self.group,
                    moderator=self.admin,
                    content_type=content_type,
                    object_id=post.pk,
                    action=action,
                    reason=long_reason,
                )
                for action in ("approve_post", "reject_post", "reject_post")
            ]
        )
        url = reverse("organization_moderation_log", args=self.group_args)
        self.client.force_login(self.admin.user)
        with patch.object(OrganizationModerationLogView, "paginate_by", 1):
            response = self.client.get(url, {"action": "reject_post"})
            self.assertEqual(response.context_data["paginator"].count, 2)
            self.assertContains(response, f'href="{url}?action=reject_post&amp;page=2"')
            self.assertContains(response, '<details class="moderation-log-note">')
            self.assertContains(response, long_reason.strip())
            second_page = self.client.get(url, {"action": "reject_post", "page": 2})
            self.assertEqual(
                [entry.action for entry in second_page.context_data["logs"]],
                ["reject_post"],
            )
        self.client.force_login(self.applicant.user)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_open_group_and_existing_member_use_their_own_membership_flow(self):
        self.client.force_login(self.applicant.user)
        self.group.is_open = True
        self.group.save(update_fields=["is_open"])
        home = self.client.get(self.home_url)
        self.assertContains(home, "Join Group")
        self.assertEqual(
            self.client.post(
                self.request_url, {"reason": "No request needed"}
            ).status_code,
            404,
        )

        self.group.members.add(self.applicant)
        self.group.is_open = False
        self.group.save(update_fields=["is_open"])
        self.assertContains(self.client.get(self.home_url), "Joined")
        self.assertRedirects(
            self.client.post(self.request_url, {"reason": "Already a member"}),
            self.home_url,
        )
        self.assertFalse(
            OrganizationRequest.objects.filter(organization=self.group).exists()
        )
