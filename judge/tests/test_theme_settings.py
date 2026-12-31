import json
from io import BytesIO, StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command, CommandError
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from bs4 import BeautifulSoup
from PIL import Image

from judge.models import Background, Language, Profile
from judge.utils.theme import NEW_YEAR, seasonal_background
from judge.views.custom_file_upload import get_user_files, get_user_storage_usage
from judge.widgets.direct_upload import generate_upload_token


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class ThemeSettingsSampleBackgroundTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3T",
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
            username="theme_user", password="password123"
        )
        self.profile, _ = Profile.objects.get_or_create(
            user=self.user, defaults={"language": self.language}
        )
        self.client = Client()
        self.client.login(username="theme_user", password="password123")

    def tearDown(self):
        cache.clear()

    def render_background_css(self, url, path="sample_backgrounds/test.jpg"):
        self.profile.background_image = path
        self.profile.save(update_fields=["background_image"])
        with patch("judge.views.theme.default_storage.url", return_value=url):
            response = self.client.get(reverse("user_list"))
        self.assertEqual(response.status_code, 200)
        styles = BeautifulSoup(response.content, "html.parser").find_all("style")
        return response, next(
            style.get_text()
            for style in styles
            if "background: url(" in style.get_text()
        )

    @patch("judge.utils.theme.ACTIVE_SEASON", None)
    def test_saved_samples_stay_visible_on_mobile_after_the_season(self):
        _, sample_css = self.render_background_css("/shared.jpg")
        self.assertIn("@media all", sample_css)
        _, personal_css = self.render_background_css(
            "/personal.jpg", "background_images/personal.jpg"
        )
        self.assertIn("@media (min-width: 800px)", personal_css)

    def test_background_css_preserves_signed_url_query_and_percent_encoding(self):
        url = (
            "https://media.example.com/Hoa_%C4%91ao.jpg"
            "?X-Amz-Expires=3600&X-Amz-Signature=abc123&other=value%2Fpart"
        )
        _, css = self.render_background_css(url)
        self.assertIn('background: url("' + url + '");', css)
        self.assertNotIn("&amp;", css)

    def test_background_url_cannot_escape_css_or_style_element(self):
        url = 'https://media.example.com/x");}</style><script>alert(1)</script>\\\n.jpg'
        response, css = self.render_background_css(url)
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertNotIn("</style>", css)
        for encoded_character in ("%22", "%3C", "%5C", "%0A"):
            self.assertIn(encoded_character, css)

    def manage(self, action, **fields):
        return self.client.post(
            reverse("manage_background"), {"action": action, **fields}
        )

    def image(self, fmt="PNG"):
        data = BytesIO()
        Image.new("RGB", (600, 400)).save(data, fmt)
        return SimpleUploadedFile("wallpaper.png", data.getvalue(), "image/png")

    def test_upload_switch_rename_clear_and_delete(self):
        response = self.manage("upload", image=self.image())
        self.assertEqual(response.status_code, 200)
        first = Background.objects.get(pk=response.json()["id"])
        path = first.image.name
        self.assertEqual(first.owner, self.profile)
        self.assertEqual(first.size, default_storage.size(path))
        second = self.manage("upload", image=self.image()).json()["id"]
        self.assertNotEqual(first.pk, second)
        self.assertEqual(self.profile.backgrounds.count(), 2)
        self.assertEqual(self.manage("select", id=first.pk).status_code, 200)
        self.assertEqual(
            self.manage("rename", id=first.pk, name="  Mùa hè  ").status_code, 200
        )
        first.refresh_from_db()
        self.assertEqual(first.name, "Mùa hè")
        self.assertEqual(first.image.name, path)
        self.assertEqual(self.manage("rename", id=first.pk, name=" ").status_code, 400)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.background_image.name, path)
        page = self.client.get(reverse("theme_settings"))
        self.assertContains(page, "Mùa hè")
        self.assertNotContains(page, 'data-action="upload_sample"')
        thumb = self.client.get(reverse("background_thumbnail", args=[first.pk]))
        self.assertEqual(thumb["Content-Type"], "image/webp")
        self.assertEqual(Image.open(BytesIO(thumb.content)).size, (360, 240))
        self.manage("clear")
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.background_image)
        self.assertTrue(default_storage.exists(path))
        self.manage("select", id=first.pk)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.manage("delete", id=first.pk).status_code, 200)
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.background_image)
        self.assertFalse(default_storage.exists(path))
        self.assertTrue(self.profile.backgrounds.filter(pk=second).exists())

    def test_sample_permissions_and_in_use_protection(self):
        self.assertEqual(
            self.manage("upload_sample", image=self.image()).status_code, 403
        )
        sample = Background.objects.create(
            image="sample_backgrounds/test.jpg", size=100, name="Test"
        )
        personal = self.manage("upload", image=self.image()).json()["id"]
        for action in ("rename", "delete"):
            self.assertEqual(
                self.manage(action, id=sample.pk, name="New").status_code, 403
            )
        self.assertEqual(self.manage("select", id=sample.pk).status_code, 200)
        self.assertTrue(
            default_storage.exists(Background.objects.get(pk=personal).image.name)
        )
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.assertEqual(
            self.manage("upload_sample", image=self.image("GIF")).status_code, 200
        )
        self.assertEqual(
            self.manage("rename", id=sample.pk, name="Summer").status_code, 200
        )
        self.assertEqual(self.manage("delete", id=sample.pk).json()["count"], 1)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.background_image.name, sample.image.name)
        self.assertContains(
            self.client.get(reverse("theme_settings")), 'data-action="upload_sample"'
        )

    @patch("judge.utils.theme.ACTIVE_SEASON", "christmas")
    def test_christmas_is_a_session_override_for_guests_and_members(self):
        Background.objects.create(
            image="sample_backgrounds/Giáng_Sinh.jpg", name="Christmas", size=4
        )
        self.profile.dynamic_effect = "rain"
        self.profile.background_image = "background_images/preserved.png"
        self.profile.save(update_fields=["dynamic_effect", "background_image"])
        toggle = reverse("seasonal_mode")
        for client in (Client(), self.client):
            page = client.get(reverse("user_list"))
            self.assertContains(page, 'id="season-toggle"')
            self.assertContains(page, 'window.DYNAMIC_EFFECT = "snow"')
            self.assertContains(page, 'id="christmas-greeting"')
            self.assertTrue(client.post(toggle, {"state": "greet"}).json()["show"])
            self.assertFalse(client.post(toggle, {"state": "greet"}).json()["show"])
            self.assertEqual(client.get(toggle).status_code, 405)
            self.assertEqual(client.post(toggle, {"state": "invalid"}).status_code, 400)
            self.assertFalse(
                client.post(toggle, {"state": "off"}).json()["seasonal_mode"]
            )
            page = client.get(reverse("user_list"))
            self.assertNotContains(page, 'id="christmas-greeting"')
            self.assertContains(page, "icons/christmas/")
            self.assertContains(
                page,
                (
                    'window.DYNAMIC_EFFECT = "rain"'
                    if client == self.client
                    else 'window.DYNAMIC_EFFECT = "none"'
                ),
            )
            self.assertTrue(
                client.post(toggle, {"state": "on"}).json()["seasonal_mode"]
            )
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.dynamic_effect, "rain")
        self.assertEqual(
            self.profile.background_image.name, "background_images/preserved.png"
        )

    @patch("judge.utils.theme.ACTIVE_SEASON", "christmas")
    def test_customization_turns_off_override_but_dark_mode_does_not(self):
        url = reverse("seasonal_mode")
        self.client.post(url, {"state": "on"})
        self.client.post(reverse("toggle_darkmode_ajax"), {"mode": "dark"})
        self.assertTrue(self.client.session["christmas_mode"])
        self.client.post(
            reverse("theme_settings"),
            {"action": "update_effect", "dynamic_effect": "none"},
        )
        self.assertFalse(self.client.session["christmas_mode"])
        self.client.post(url, {"state": "on"})
        self.manage("clear")
        self.assertFalse(self.client.session["christmas_mode"])
        self.assertTrue(self.client.session["darkmode"])

    @patch("judge.utils.theme.ACTIVE_SEASON", "new_year")
    def test_new_year_is_independent_of_christmas(self):
        bg = Background.objects.create(
            image=seasonal_background(), name="New Year", size=4
        )
        toggle = reverse("seasonal_mode")
        for client in (Client(), self.client):
            with patch("judge.utils.theme.ACTIVE_SEASON", "christmas"):
                client.post(toggle, {"state": "off"})
            page = client.get(reverse("user_list"))
            self.assertContains(page, "icons/new-year/")
            self.assertContains(page, 'data-year="%s"' % NEW_YEAR)
            self.assertContains(page, 'window.DYNAMIC_EFFECT = "fireflies"')
            self.assertNotContains(page, "christmas.js")
            self.assertTrue(client.post(toggle, {"state": "greet"}).json()["show"])
            self.assertFalse(client.post(toggle, {"state": "greet"}).json()["show"])
            self.assertFalse(
                client.post(toggle, {"state": "off"}).json()["seasonal_mode"]
            )
            self.assertEqual(
                client.post(toggle, {"state": "on"}).json()["seasonal_path"],
                bg.image.name,
            )
            self.assertFalse(client.session["christmas_mode"])
        self.manage("clear")
        self.assertFalse(self.client.session[f"new_year_{NEW_YEAR}_mode"])

    @patch("judge.utils.theme.ACTIVE_SEASON", None)
    def test_manual_end_of_christmas(self):
        page = self.client.get(reverse("theme_settings"))
        self.assertNotContains(page, 'id="season-toggle"')
        self.assertNotContains(page, "icons/christmas/")
        self.assertContains(page, 'window.DYNAMIC_EFFECT = "none"')
        self.assertEqual(
            self.client.post(reverse("seasonal_mode"), {"state": "on"}).status_code,
            404,
        )

    @patch("judge.utils.theme.ACTIVE_SEASON", "christmas")
    def test_sample_delete_reconfirms_count_and_preserves_effects(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        sample = Background.objects.create(
            image="sample_backgrounds/Giáng_Sinh.jpg", name="Christmas", size=4
        )
        self.assertTrue(
            self.client.post(reverse("seasonal_mode"), {"state": "on"}).json()[
                "seasonal_path"
            ]
        )
        self.assertEqual(self.manage("preview_delete", id=sample.pk).json()["count"], 0)
        self.manage("select", id=sample.pk)
        other, _ = Profile.objects.get_or_create(
            user=User.objects.create_user("second"),
            defaults={"language": self.language},
        )
        Profile.objects.filter(pk=other.pk).update(
            background_image=sample.image.name, dynamic_effect="rain"
        )
        personal = Background.objects.create(
            owner=other,
            image="background_images/personal.jpg",
            name="Personal",
            size=12,
        )
        changed = self.manage("delete", id=sample.pk, confirmed_count=0)
        self.assertEqual(changed.json()["count"], 2)
        self.assertTrue(Background.objects.filter(pk=sample.pk).exists())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.manage("delete", id=sample.pk, confirmed_count=2).json()["success"]
            )
        other.refresh_from_db()
        self.profile.refresh_from_db()
        self.assertFalse(other.background_image)
        self.assertFalse(self.profile.background_image)
        self.assertEqual(other.dynamic_effect, "rain")
        self.assertTrue(Background.objects.filter(pk=personal.pk).exists())
        self.assertFalse(
            self.client.post(reverse("seasonal_mode"), {"state": "on"}).json()[
                "seasonal_path"
            ]
        )
        self.assertEqual(self.manage("select", id=sample.pk).status_code, 404)

    def test_private_images_are_owner_only(self):
        other, _ = Profile.objects.get_or_create(
            user=User.objects.create_user("other"), defaults={"language": self.language}
        )
        bg = Background.objects.create(
            owner=other, image="private.png", name="secret", size=34
        )
        for action in ("select", "delete", "rename"):
            self.assertEqual(self.manage(action, id=bg.pk, name="x").status_code, 404)
        self.assertEqual(
            self.client.get(reverse("background_thumbnail", args=[bg.pk])).status_code,
            404,
        )
        self.assertNotContains(
            self.client.get(reverse("theme_settings")), "private.png"
        )

    def test_image_limits_and_shared_storage(self):
        bad = SimpleUploadedFile("fake.png", b"not an image")
        self.assertEqual(self.manage("upload", image=bad).status_code, 400)
        self.assertEqual(
            self.manage("upload", image=self.image("GIF")).status_code, 400
        )
        self.assertEqual(
            self.manage(
                "upload",
                image=SimpleUploadedFile("big.jpg", b"x" * (5 * 1024 * 1024 + 1)),
            ).status_code,
            400,
        )
        default_storage.save(
            "user_uploads/theme_user/existing.txt", ContentFile(b"1234")
        )
        with self.settings(DMOJ_MAX_FILES_PER_USER=1):
            self.assertEqual(self.manage("upload", image=self.image()).status_code, 400)
        with self.settings(DMOJ_USER_MAX_STORAGE=self.image().size + 3):
            self.assertEqual(self.manage("upload", image=self.image()).status_code, 400)
        self.assertEqual(self.manage("upload", image=self.image()).status_code, 200)
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        with self.settings(DMOJ_MAX_FILES_PER_USER=2):
            response = self.client.post(
                reverse("user_file_upload_config"),
                {"filename": "test.txt", "file_size": 1},
            )
            self.assertEqual(response.status_code, 400)
        with self.settings(DMOJ_ADMIN_MAX_STORAGE=self.image().size + 4):
            key = default_storage.save(
                "user_uploads/theme_user/new.txt", ContentFile(b"x")
            )
            response = self.client.post(
                reverse("user_file_upload_confirm"), {"file_key": key}
            )
            self.assertEqual(response.status_code, 400)
            self.assertFalse(default_storage.exists(key))

    def test_my_files_shares_count_but_keeps_access_restricted(self):
        self.assertEqual(
            self.client.get(reverse("custom_file_upload")).status_code, 403
        )
        self.manage("upload", image=self.image())
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        default_storage.save("user_uploads/theme_user/notes.txt", ContentFile(b"notes"))
        get_user_files.dirty(self.user.username)
        page = self.client.get(reverse("custom_file_upload"))
        self.assertContains(page, reverse("theme_settings"))
        before = get_user_storage_usage(self.user.username, self.user)
        self.assertEqual(before["background_count"], 1)
        self.assertContains(page, f'<span id="file-count">{before["count"]}</span>')
        response = self.client.post(
            reverse("user_file_delete", args=["notes.txt"]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.json()["storage"]["count"], before["count"] - 1)

    def test_import_skips_files_without_matching_ownership(self):
        path = default_storage.save(
            f"background_images/bg_user_{self.profile.pk}0_abc.jpg", self.image("JPEG")
        )
        self.profile.background_image = path
        self.profile.save(update_fields=["background_image"])
        errors = StringIO()
        call_command("import_backgrounds", stdout=StringIO(), stderr=errors)
        self.assertIn("Unverified ownership", errors.getvalue())
        self.assertFalse(self.profile.backgrounds.exists())
        self.assertTrue(default_storage.exists(path))

    @patch("judge.utils.theme.ACTIVE_SEASON", "new_year")
    def test_deleting_unselected_image_preserves_newer_selection_and_override(self):
        old = self.manage("upload", image=self.image()).json()["id"]
        recent = self.manage("upload", image=self.image()).json()["id"]
        self.client.post(reverse("seasonal_mode"), {"state": "on"})
        self.assertEqual(self.manage("delete", id=old).status_code, 200)
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.background_image.name,
            Background.objects.get(pk=recent).image.name,
        )
        self.assertTrue(self.client.session[f"new_year_{NEW_YEAR}_mode"])

    def test_truncated_jpeg_does_not_replace_current_background(self):
        original = self.manage("upload", image=self.image()).json()["id"]
        jpeg = self.image("JPEG").read()
        truncated = SimpleUploadedFile(
            "truncated.jpg", jpeg[: len(jpeg) // 2], "image/jpeg"
        )
        self.assertEqual(self.manage("upload", image=truncated).status_code, 400)
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.background_image.name,
            Background.objects.get(pk=original).image.name,
        )
        self.assertEqual(self.profile.backgrounds.count(), 1)

    def test_missing_original_does_not_prevent_import(self):
        self.profile.background_image = (
            f"profile_images/bg_user_{self.profile.pk}_missing.jpg"
        )
        self.profile.save(update_fields=["background_image"])
        default_storage.save("sample_backgrounds/test.png", self.image())
        errors = StringIO()
        call_command("import_backgrounds", stdout=StringIO(), stderr=errors)
        self.assertIn("missing.jpg", errors.getvalue())
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.background_image.name,
            f"profile_images/bg_user_{self.profile.pk}_missing.jpg",
        )
        self.assertFalse(self.profile.backgrounds.exists())
        self.assertTrue(
            Background.objects.filter(image="sample_backgrounds/test.png").exists()
        )

    def test_import_is_idempotent_and_preserves_legacy_gif(self):
        path = default_storage.save(
            f"profile_images/bg_user_{self.profile.pk}_old.gif", self.image("GIF")
        )
        default_storage.save("sample_backgrounds/a.jpg", self.image("JPEG"))
        self.profile.background_image = path
        self.profile.save(update_fields=["background_image"])
        with self.settings(DMOJ_USER_MAX_STORAGE=1):
            call_command("import_backgrounds", stdout=StringIO())
            bg = self.profile.backgrounds.get()
            self.manage("rename", id=bg.pk, name="My old GIF")
            call_command("import_backgrounds", stdout=StringIO())
            self.assertEqual(
                Background.objects.filter(
                    image__in=[path, "sample_backgrounds/a.jpg"]
                ).count(),
                2,
            )
            self.assertEqual(self.profile.backgrounds.get().name, "My old GIF")
            self.assertEqual(self.manage("upload", image=self.image()).status_code, 400)
            self.profile.refresh_from_db()
            self.assertEqual(self.profile.background_image.name, path)
            self.assertEqual(bg.size, default_storage.size(path))


class ThemeDirectUploadSampleBackgroundTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3D",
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
            username="theme_upload_user", password="password123"
        )
        self.profile, _ = Profile.objects.get_or_create(
            user=self.user, defaults={"language": self.language}
        )
        self.client = Client()
        self.client.login(username="theme_upload_user", password="password123")

    def tearDown(self):
        cache.clear()

    def make_background_upload_token(self):
        return generate_upload_token(
            profile_id=self.profile.id,
            model_name="judge.Profile",
            object_id=self.profile.pk,
            field_name="background_image",
            max_size=None,
            upload_to="background_images",
            prefix="bg_user",
        )

    @patch("judge.views.direct_upload.default_storage")
    def test_stale_upload_cannot_replace_selection(self, mock_storage):
        self.profile.background_image = "sample_backgrounds/current.jpg"
        self.profile.save(update_fields=["background_image"])

        response = self.client.post(
            reverse("direct_upload_save"),
            data=json.dumps(
                {
                    "file_key": "background_images/new.jpg",
                    "upload_token": self.make_background_upload_token(),
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 409)
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.background_image.name, "sample_backgrounds/current.jpg"
        )
        mock_storage.delete.assert_not_called()

    @patch("judge.views.direct_upload.default_storage")
    def test_stale_delete_cannot_clear_selection(self, mock_storage):
        self.profile.background_image = "sample_backgrounds/current.jpg"
        self.profile.save(update_fields=["background_image"])

        response = self.client.post(
            reverse("direct_upload_delete"),
            data=json.dumps({"upload_token": self.make_background_upload_token()}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 409)
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.background_image.name, "sample_backgrounds/current.jpg"
        )
        mock_storage.delete.assert_not_called()


@override_settings(
    STORAGES={"default": {"BACKEND": "django.core.files.storage.InMemoryStorage"}}
)
class NewYearInstallationTest(TestCase):
    def test_install_is_repeatable_and_preserves_renames(self):
        call_command("install_new_year_background", stdout=StringIO())
        bg = Background.objects.get(owner=None)
        self.assertEqual(bg.size, bg.image.size)
        bg.name = "Custom"
        bg.save()
        call_command("install_new_year_background", stdout=StringIO())
        self.assertEqual(Background.objects.get().name, "Custom")
        self.assertTrue(default_storage.exists(bg.image.name))
        self.addCleanup(default_storage.delete, bg.image.name)

    @patch("judge.utils.theme.ACTIVE_SEASON", "new_year")
    def test_refuse_to_overwrite_existing_file(self):
        path = seasonal_background()
        self.addCleanup(default_storage.delete, path)
        default_storage.save(path, ContentFile(b"existing"))
        with self.assertRaises(CommandError):
            call_command("install_new_year_background", stdout=StringIO())
        self.assertFalse(Background.objects.exists())
        with default_storage.open(path) as image:
            self.assertEqual(image.read(), b"existing")
