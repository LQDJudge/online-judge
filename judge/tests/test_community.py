from django.test import TestCase
from django.contrib.auth.models import User

from judge.models import Organization, Profile, Language


class OrganizationCommunityTestCase(TestCase):
    """Test cases for Community (is_community) feature"""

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
        # Create users with language
        self.admin_user = User.objects.create_user(
            username="admin_user", password="password123"
        )
        self.admin_profile, _ = Profile.objects.get_or_create(
            user=self.admin_user, defaults={"language": self.language}
        )

        self.mod_user = User.objects.create_user(
            username="mod_user", password="password123"
        )
        self.mod_profile, _ = Profile.objects.get_or_create(
            user=self.mod_user, defaults={"language": self.language}
        )

        self.regular_user = User.objects.create_user(
            username="regular_user", password="password123"
        )
        self.regular_profile, _ = Profile.objects.get_or_create(
            user=self.regular_user, defaults={"language": self.language}
        )

        # Create a regular organization
        self.regular_org = Organization.objects.create(
            name="Regular Org",
            slug="regular-org",
            short_name="RegOrg",
            about="A regular organization",
            registrant=self.admin_profile,
            is_open=True,
            is_community=False,
        )
        self.regular_org.admins.add(self.admin_profile)

        # Create a community
        self.community = Organization.objects.create(
            name="Test Community",
            slug="test-community",
            short_name="TestCom",
            about="A test community",
            registrant=self.admin_profile,
            is_open=True,
            is_community=True,
        )
        self.community.admins.add(self.admin_profile)
        self.community.moderators.add(self.mod_profile)

    def test_moderation_permissions_by_role(self):
        for role, profile, admin, moderator in (
            ("admin", self.admin_profile, True, False),
            ("moderator", self.mod_profile, False, True),
            ("member", self.regular_profile, False, False),
        ):
            with self.subTest(role=role):
                self.assertEqual(self.community.is_admin(profile), admin)
                self.assertEqual(self.community.is_moderator(profile), moderator)
                self.assertEqual(
                    self.community.can_moderate(profile), admin or moderator
                )
        self.assertFalse(self.community.can_moderate(None))

    def test_moderator_ids_are_scoped_to_organization(self):
        self.assertCountEqual(self.community.get_moderator_ids(), [self.mod_profile.id])
        self.assertCountEqual(self.regular_org.get_moderator_ids(), [])

    def test_community_always_open_on_create(self):
        """Test that communities are always open when created"""
        community = Organization.objects.create(
            name="New Community",
            slug="new-community",
            short_name="NewCom",
            about="A new community",
            registrant=self.admin_profile,
            is_open=False,  # Try to create as closed
            is_community=True,
        )
        self.assertTrue(community.is_open)

    def test_community_always_open_on_save(self):
        """Test that communities are always open when saved"""
        # Set is_open to False directly
        self.community.is_open = False
        self.community.save()
        self.community.refresh_from_db()
        # Should still be open because it's a community
        self.assertTrue(self.community.is_open)

    def test_regular_org_can_be_closed(self):
        """Test that regular orgs can be closed"""
        self.regular_org.is_open = False
        self.regular_org.save()
        self.regular_org.refresh_from_db()
        self.assertFalse(self.regular_org.is_open)
