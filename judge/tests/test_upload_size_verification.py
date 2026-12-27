import json
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils.translation import gettext as _

from judge.forms import EditOrganizationForm
from judge.models import Language, Organization, Profile
from judge.widgets.direct_upload import generate_upload_token


class UserFileUploadConfirmSizeTest(TestCase):
    """Test that user_file_upload_confirm rejects oversized files."""

    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3C",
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
        cache.clear()
        self.user = User.objects.create_user(
            username="size_test_user", password="password123"
        )
        self.user.is_superuser = True
        self.user.save()
        self.profile, _ = Profile.objects.get_or_create(
            user=self.user, defaults={"language": self.language}
        )
        self.client = Client()
        self.client.login(username="size_test_user", password="password123")

    def tearDown(self):
        cache.clear()

    @patch("judge.views.custom_file_upload.get_user_files")
    @patch("judge.views.custom_file_upload.storage_get_file_size")
    @patch("judge.views.custom_file_upload.storage_delete_file")
    @patch("judge.views.custom_file_upload.default_storage")
    def test_confirm_rejects_oversized_file(
        self, mock_storage, mock_delete, mock_get_size, mock_get_files
    ):
        """Confirm should reject and delete a file that exceeds max_file_size."""
        # File is 100MB, max is 50MB for admin
        mock_get_size.return_value = 100 * 1024 * 1024

        response = self.client.post(
            reverse("user_file_upload_confirm"),
            data=json.dumps({"file_key": "user_uploads/size_test_user/big_file.zip"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(
            data["error"],
            _("File size exceeds maximum allowed. File has been removed."),
        )

        # Verify the oversized file was deleted
        mock_delete.assert_called_once()

    @patch("judge.views.custom_file_upload.get_user_files")
    @patch("judge.views.custom_file_upload.storage_get_file_size")
    @patch("judge.views.custom_file_upload.default_storage")
    def test_confirm_accepts_valid_file(
        self, mock_storage, mock_get_size, mock_get_files
    ):
        """Confirm should accept a file within size limits."""
        mock_get_size.return_value = 1024  # 1KB
        mock_get_files.return_value = [{"name": "small.txt", "size": 1024}]
        mock_get_files.dirty = MagicMock()
        mock_storage.url = lambda x: f"/media/{x}"

        response = self.client.post(
            reverse("user_file_upload_confirm"),
            data=json.dumps({"file_key": "user_uploads/size_test_user/small.txt"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])

    @patch("judge.views.custom_file_upload.get_user_files")
    @patch("judge.views.custom_file_upload.storage_get_file_size")
    @patch("judge.views.custom_file_upload.storage_delete_file")
    @patch("judge.views.custom_file_upload.default_storage")
    def test_confirm_rejects_when_quota_exceeded(
        self, mock_storage, mock_delete, mock_get_size, mock_get_files
    ):
        """Confirm should reject and delete file if total storage exceeds quota."""
        # File itself is within per-file limit (10MB), but total exceeds 500MB admin quota
        mock_get_size.return_value = 10 * 1024 * 1024
        mock_get_files.return_value = [
            {"name": "existing.zip", "size": 495 * 1024 * 1024},
            {"name": "new_file.zip", "size": 10 * 1024 * 1024},
        ]
        mock_get_files.dirty = MagicMock()

        response = self.client.post(
            reverse("user_file_upload_confirm"),
            data=json.dumps({"file_key": "user_uploads/size_test_user/new_file.zip"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(
            data["error"], _("Storage quota exceeded. File has been removed.")
        )
        mock_delete.assert_called_once()

    @patch("judge.views.custom_file_upload.storage_get_file_size")
    def test_confirm_checks_exact_user_directory(self, get_size):
        response = self.client.post(
            reverse("user_file_upload_confirm"),
            {"file_key": "user_uploads/size_test_user2/other.txt"},
        )
        self.assertEqual(response.status_code, 400)
        get_size.assert_not_called()

    def test_confirm_rejects_path_traversal(self):
        """Confirm should reject file_key outside user's storage path."""
        response = self.client.post(
            reverse("user_file_upload_confirm"),
            data=json.dumps({"file_key": "user_uploads/other_user/secret.txt"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(data["error"], _("Invalid file path"))


class SaveToModelSizeTest(TestCase):
    """Verify direct upload authorization, storage checks and cleanup."""

    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3V",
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
        cache.clear()
        self.user = User.objects.create_user(
            username="widget_test_user", password="password123"
        )
        self.profile, _ = Profile.objects.get_or_create(
            user=self.user, defaults={"language": self.language}
        )
        self.client = Client()
        self.client.login(username="widget_test_user", password="password123")

    def tearDown(self):
        cache.clear()

    def token(self, max_size=1024):
        return generate_upload_token(
            profile_id=self.profile.id,
            model_name="judge.Profile",
            object_id=self.profile.pk,
            field_name="profile_image",
            max_size=max_size,
            upload_to="profile_images",
            prefix="user",
        )

    def configure(self, token):
        response = self.client.post(
            reverse("direct_upload_config"),
            {"upload_token": token, "filename": "avatar.png", "file_size": 10},
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["file_key"]

    def save_avatar(self, token, key):
        return self.client.post(
            reverse("direct_upload_save"),
            data=json.dumps({"upload_token": token, "file_key": key}),
            content_type="application/json",
        )

    def set_avatar(self, path):
        self.profile.profile_image = path
        self.profile.save(update_fields=["profile_image"])

    @patch("judge.views.direct_upload.default_storage")
    def test_only_latest_key_issued_for_this_widget_can_be_saved(self, storage):
        token = self.token()
        old = self.configure(token)
        current = self.configure(token)
        other = self.token()
        self.assertEqual(self.save_avatar(other, current).status_code, 400)
        for key in (
            old,
            self.configure(other),
            f"profile_images/user_{self.profile.pk}_unissued.png",
            f"profile_images/user_{self.profile.pk + 1}_other.png",
            "sample_backgrounds/winter.jpg",
            "background_images/test.jpg",
            "profile_images/bg_user_10_old.jpg",
        ):
            self.assertEqual(self.save_avatar(token, key).status_code, 400)
        storage.size.assert_not_called()
        storage.delete.assert_not_called()
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.profile_image)

    @patch("judge.views.direct_upload.default_storage")
    def test_save_rejects_oversized_file(self, storage):
        token = self.token()
        key = self.configure(token)
        storage.size.return_value = 1025
        self.assertEqual(self.save_avatar(token, key).status_code, 400)
        storage.delete.assert_called_once_with(key)
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.profile_image)

    @patch("judge.views.direct_upload.default_storage")
    def test_unverifiable_file_preserves_avatar_even_without_size_limit(self, storage):
        old = f"profile_images/user_{self.profile.pk}_original.png"
        self.set_avatar(old)
        token = self.token(max_size=None)
        key = self.configure(token)
        storage.size.side_effect = FileNotFoundError()
        self.assertEqual(self.save_avatar(token, key).status_code, 400)
        storage.size.side_effect = OSError()
        with self.assertLogs("judge.views.direct_upload", level="ERROR"):
            self.assertEqual(self.save_avatar(token, key).status_code, 503)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.profile_image.name, old)
        storage.delete.assert_not_called()

    @patch("judge.views.direct_upload.default_storage")
    def test_replace_and_remove_owned_avatar(self, storage):
        old = f"profile_images/user_{self.profile.pk}_original.png"
        self.set_avatar(old)
        token = self.token()
        key = self.configure(token)
        storage.size.return_value = 1024
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.save_avatar(token, key).status_code, 200)
            storage.delete.assert_not_called()
        storage.delete.assert_called_once_with(old)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.profile_image.name, key)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("direct_upload_delete"), {"upload_token": token}
            )
        self.assertEqual(response.status_code, 200)
        storage.delete.assert_called_with(key)
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.profile_image)

    @patch("judge.views.direct_upload.default_storage")
    def test_replace_and_remove_preserve_unowned_objects(self, storage):
        token = self.token()
        key = self.configure(token)
        storage.size.return_value = 10
        with self.assertLogs("judge.views.direct_upload", level="WARNING"):
            with self.captureOnCommitCallbacks(execute=True):
                self.set_avatar(f"profile_images/user_{self.profile.pk}0_other.png")
                self.assertEqual(self.save_avatar(token, key).status_code, 200)
                self.set_avatar("profile_images/legacy.png")
                response = self.client.post(
                    reverse("direct_upload_delete"), {"upload_token": token}
                )
                self.assertEqual(response.status_code, 200)
        storage.delete.assert_not_called()

    @patch("judge.views.direct_upload.default_storage")
    def test_organization_cover_cleanup_follows_object_and_commit(self, storage):
        org = Organization.objects.create(
            pk=self.profile.pk + 100,
            name="Upload test",
            slug="upload-test",
            registrant=self.profile,
        )
        old = f"organization_covers/cover_organization_{org.pk}_original.png"
        org.cover_image = old
        org.save(update_fields=["cover_image"])
        form = EditOrganizationForm(instance=org, profile=self.profile)
        widget = form.fields["cover_image"].widget
        token = widget.get_context("cover_image", org.cover_image, {})["widget"][
            "upload_token"
        ]
        key = self.configure(token)
        self.assertTrue(
            key.startswith(f"organization_covers/cover_organization_{org.pk}_")
        )
        storage.size.return_value = 10
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                response = self.client.post(
                    reverse("direct_upload_delete"), {"upload_token": token}
                )
                self.assertEqual(response.status_code, 200)
                transaction.set_rollback(True)
        org.refresh_from_db()
        self.assertEqual(org.cover_image.name, old)
        storage.delete.assert_not_called()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("direct_upload_save"), {"upload_token": token, "file_key": key}
            )
        self.assertEqual(response.status_code, 200)
        org.refresh_from_db()
        self.assertEqual(org.cover_image.name, key)
        storage.delete.assert_called_once_with(old)

    def test_local_upload_round_trip(self):
        with TemporaryDirectory() as root, self.settings(
            MEDIA_ROOT=root,
            STORAGES={
                "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                "staticfiles": {
                    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
                },
            },
        ):
            token = self.token()
            config = self.client.post(
                reverse("direct_upload_config"),
                {"upload_token": token, "filename": "avatar.png", "file_size": 3},
            ).json()
            key = config["file_key"]
            response = self.client.post(
                config["upload_url"],
                {"file": SimpleUploadedFile("avatar.png", b"abc")},
                HTTP_X_UPLOAD_TOKEN=config["token"],
            )
            self.assertEqual(response.json()["file_key"], key)
            self.assertEqual(self.save_avatar(token, key).status_code, 200)
            self.assertTrue(default_storage.exists(key))
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("direct_upload_delete"), {"upload_token": token}
                )
            self.assertEqual(response.status_code, 200)
            self.assertFalse(default_storage.exists(key))
