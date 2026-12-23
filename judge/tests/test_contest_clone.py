from copy import deepcopy
from types import SimpleNamespace

from django.contrib.auth.models import Group, Permission, User
from django.http import Http404
from django.test import RequestFactory, TestCase
from django.utils import timezone

from judge.models import (
    Organization,
    Profile,
    Language,
    Contest,
    Course,
)
from judge.models.course import CourseContest
from judge.views.contests import ContestClone, is_contest_clonable


class ContestCloneTestCase(TestCase):
    """Test cases for Contest cloning and is_organization_private behavior"""

    @classmethod
    def setUpTestData(cls):
        # Create default language required for Profile
        cls.language, _ = Language.objects.get_or_create(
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

    def setUp(self):
        # Create user
        self.user = User.objects.create_user(
            username="test_user_clone", password="password123"
        )
        self.profile, _ = Profile.objects.get_or_create(
            user=self.user, defaults={"language": self.language}
        )

        # Create organizations
        self.org1 = Organization.objects.create(
            name="Test Org Clone 1",
            slug="test-org-clone-1",
            short_name="TOC1",
            about="A test organization",
            registrant=self.profile,
            is_open=True,
        )
        self.org2 = Organization.objects.create(
            name="Test Org Clone 2",
            slug="test-org-clone-2",
            short_name="TOC2",
            about="A second test organization",
            registrant=self.profile,
            is_open=True,
        )

        # Create a course
        self.course = Course.objects.create(
            name="Test Course Clone",
            slug="test-course-clone",
            about="Test course description",
            is_open=True,
        )

    def _create_contest(self, key):
        """Helper to create a contest"""
        now = timezone.now()
        return Contest.objects.create(
            key=key,
            name=f"Test Contest {key}",
            start_time=now,
            end_time=now + timezone.timedelta(hours=2),
        )

    def test_group_permission_cannot_skip_wait(self):
        self.org1.admins.add(self.profile)
        group = Group.objects.create(name="Contest cloners")
        group.permissions.add(
            Permission.objects.get(
                content_type__app_label="judge", codename="clone_contest"
            )
        )
        self.user.groups.add(group)
        self.assertTrue(self.user.has_perm("judge.clone_contest"))
        request = SimpleNamespace(user=self.user, profile=self.profile)
        contest = self._create_contest("clonewait")
        for hours_after_end in (-3, -1, 23, 24):
            with self.subTest(hours_after_end=hours_after_end):
                contest._now = contest.end_time + timezone.timedelta(
                    hours=hours_after_end
                )
                self.assertFalse(is_contest_clonable(request, contest))
        contest._now = contest.end_time + timezone.timedelta(days=1, seconds=1)
        self.assertTrue(is_contest_clonable(request, contest))

    def test_access_code_rules_still_apply_after_wait(self):
        self.org1.admins.add(self.profile)
        request = SimpleNamespace(user=self.user, profile=self.profile)
        contest = self._create_contest("protectedclone")
        contest.access_code = "private"
        contest._now = contest.end_time + timezone.timedelta(days=2)
        self.assertFalse(is_contest_clonable(request, contest))
        self.user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="judge", codename="clone_contest"
            )
        )
        request.user = User.objects.get(pk=self.user.pk)
        self.assertTrue(is_contest_clonable(request, contest))

    def test_early_clone_requires_current_authorship_or_superuser(self):
        self.org1.admins.add(self.profile)
        request = SimpleNamespace(user=self.user, profile=self.profile)
        contest = self._create_contest("cloneauthor")
        contest.authors.add(self.profile)
        self.assertTrue(is_contest_clonable(request, contest))
        contest.authors.remove(self.profile)
        contest.curators.add(self.profile)
        self.assertFalse(is_contest_clonable(request, contest))
        self.user.is_superuser = True
        self.assertTrue(is_contest_clonable(request, contest))

    def test_author_still_needs_a_destination(self):
        contest = self._create_contest("nodestination")
        contest.authors.add(self.profile)
        request = SimpleNamespace(user=self.user, profile=self.profile)
        self.assertFalse(is_contest_clonable(request, contest))

    def test_clone_post_checks_authorization_before_creating_copy(self):
        self.org1.admins.add(self.profile)
        contest = self._create_contest("clonesource")
        contest.is_visible = True
        contest.save()
        request = RequestFactory().post(
            "/",
            {
                "key": "clonecopy",
                "target_type": "organization",
                "organization": self.org1.pk,
            },
        )
        request.user = self.user
        request.profile = self.profile
        view = ContestClone()
        view.setup(request, contest=contest.key)
        with self.assertRaises(Http404):
            view.post(request)
        self.assertFalse(Contest.objects.filter(key="clonecopy").exists())

        contest.authors.add(self.profile)
        view = ContestClone()
        view.setup(request, contest=contest.key)
        self.assertEqual(view.post(request).status_code, 302)
        self.assertTrue(
            Contest.objects.filter(key="clonecopy", is_visible=False).exists()
        )

    def test_clone_contest_to_organization_sets_is_organization_private(self):
        """Cloning a contest to an organization should set is_organization_private=True"""
        original = self._create_contest("original_org")
        self.assertFalse(original.is_organization_private)

        # Simulate clone to organization
        cloned = deepcopy(original)
        cloned.pk = None
        cloned.key = "cloned_org"
        cloned.save()
        cloned.organizations.set([self.org1])

        cloned.refresh_from_db()
        self.assertTrue(cloned.is_organization_private)
        self.assertEqual(cloned.organizations.count(), 1)

    def test_clone_contest_to_course_clears_organizations(self):
        """Cloning a contest to a course should clear organizations and set is_organization_private=False"""
        # Create original contest with organizations
        original = self._create_contest("original_course")
        original.organizations.add(self.org1, self.org2)
        original.refresh_from_db()
        self.assertTrue(original.is_organization_private)
        self.assertEqual(original.organizations.count(), 2)

        # Simulate clone to course
        cloned = deepcopy(original)
        cloned.pk = None
        cloned.key = "cloned_course"
        cloned.is_in_course = True
        cloned.save()
        cloned.organizations.clear()  # This is the fix we added

        # Create CourseContest link
        CourseContest.objects.create(
            course=self.course,
            contest=cloned,
            order=1,
            points=0,
        )

        cloned.refresh_from_db()
        self.assertFalse(cloned.is_organization_private)
        self.assertEqual(cloned.organizations.count(), 0)
        self.assertTrue(cloned.is_in_course)

    def test_clone_public_contest_to_course_stays_not_private(self):
        """Cloning a public contest (no orgs) to a course keeps is_organization_private=False"""
        original = self._create_contest("public_to_course")
        self.assertFalse(original.is_organization_private)

        # Simulate clone to course
        cloned = deepcopy(original)
        cloned.pk = None
        cloned.key = "cloned_public_course"
        cloned.is_in_course = True
        cloned.save()
        cloned.organizations.clear()

        CourseContest.objects.create(
            course=self.course,
            contest=cloned,
            order=1,
            points=0,
        )

        cloned.refresh_from_db()
        self.assertFalse(cloned.is_organization_private)
        self.assertEqual(cloned.organizations.count(), 0)

    def test_clone_org_contest_to_different_org(self):
        """Cloning a contest from one org to another should update organizations correctly"""
        # Create original contest with org1
        original = self._create_contest("org1_contest")
        original.organizations.add(self.org1)
        original.refresh_from_db()
        self.assertTrue(original.is_organization_private)

        # Clone to org2
        cloned = deepcopy(original)
        cloned.pk = None
        cloned.key = "cloned_to_org2"
        cloned.save()
        cloned.organizations.set([self.org2])

        cloned.refresh_from_db()
        self.assertTrue(cloned.is_organization_private)
        self.assertEqual(cloned.organizations.count(), 1)
        self.assertIn(self.org2, cloned.organizations.all())
        self.assertNotIn(self.org1, cloned.organizations.all())
