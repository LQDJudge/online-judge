from datetime import timedelta

from django.contrib.auth.models import AnonymousUser, Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from judge.models import Contest, ContestPublicRequest, Language, Profile


def _profile(username, language, is_superuser=False, add_problem=False):
    if is_superuser:
        user = User.objects.create_superuser(username, f"{username}@x.com", "pw")
    else:
        user = User.objects.create_user(username, f"{username}@x.com", "pw")
    if add_problem:
        user.user_permissions.add(Permission.objects.get(codename="add_problem"))
    profile, _ = Profile.objects.get_or_create(
        user=user, defaults={"language": language}
    )
    # Re-fetch so the permission cache reflects the granted perm.
    return Profile.objects.get(pk=profile.pk)


class ContestCanRequestPublicTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language = Language.get_python3()
        cls.superuser = _profile("crp_admin", cls.language, is_superuser=True)
        cls.qualified_author = _profile("crp_qauth", cls.language, add_problem=True)
        cls.unqualified_author = _profile("crp_uauth", cls.language, add_problem=False)
        cls.qualified_outsider = _profile("crp_qout", cls.language, add_problem=True)

        now = timezone.now()
        cls.contest = Contest.objects.create(
            key="crpc",
            name="CRP Contest",
            description="x",
            start_time=now,
            end_time=now + timedelta(hours=3),
            is_visible=False,
            is_rated=False,
            format_name="default",
        )
        cls.contest.authors.add(cls.qualified_author, cls.unqualified_author)
        for lookup in (cls.contest._author_ids, cls.contest._curator_ids):
            lookup.dirty(cls.contest)
            cls.addClassCleanup(lookup.dirty, cls.contest)

    def test_publication_permissions(self):
        for profile, expected in (
            (self.superuser, True),
            (self.qualified_author, True),
            (self.unqualified_author, False),
            (self.qualified_outsider, False),
        ):
            with self.subTest(user=profile.user.username):
                self.assertEqual(
                    self.contest.can_request_public_by(profile.user), expected
                )
        self.assertFalse(self.contest.can_request_public_by(AnonymousUser()))

    def test_unqualified_author_cannot_create_publication_request(self):
        self.client.force_login(self.unqualified_author.user)
        response = self.client.post(
            reverse("contest_request_public", args=[self.contest.key])
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            ContestPublicRequest.objects.filter(contest=self.contest).exists()
        )
