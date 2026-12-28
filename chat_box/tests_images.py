from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from PIL import Image

from chat_box.models import Message, Room
from chat_box.services.images import image_prefix
from judge.models import Language, Profile
from judge.moderation_images import read_uploaded_moderation_image


@override_settings(
    PAGEDOWN_IMAGE_UPLOAD_ENABLED=True,
    MEDIA_URL="/media/",
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    },
)
class ChatImageTests(TestCase):
    fixtures = ["language_small"]

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=folder.name))
        user = User.objects.create_user("image-sender", is_staff=True)
        self.profile = Profile.objects.create(
            user=user, language=Language.objects.first()
        )
        self.client.force_login(user)
        self.room = Room.get_or_create_room(self.profile, self.profile)

    def upload(self, data, room=""):
        return self.client.post(
            reverse("chat_upload_image"),
            {
                "room": room,
                "image": SimpleUploadedFile("private.png", data, "image/png"),
            },
        )

    def post(self, body, room=""):
        return self.client.post(
            reverse("post_chat_message"), {"room": room, "body": body}
        )

    def test_only_clean_image_is_stored(self):
        stream = BytesIO()
        Image.new("RGB", (12, 10)).save(stream, "PNG")
        response = self.upload(stream.getvalue() + b"trailing data")
        self.assertEqual(response.status_code, 200)
        url = response.json()["url"]
        self.assertTrue(url.startswith(image_prefix()))
        self.assertNotIn("private", url)
        with default_storage.open(url.removeprefix("/media/")) as f:
            self.assertNotIn(b"trailing data", f.read())
        body = "a" * 200 + f"![]({url})" * 2
        result = self.post(body)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(Message.objects.get(pk=result.json()["message_id"]).body, body)

    def test_orientation_is_preserved_without_camera_metadata(self):
        image = Image.new("RGB", (12, 10))
        exif = image.getexif()
        exif[274] = 6
        exif[315] = "Private name"
        stream = BytesIO()
        image.save(stream, "JPEG", exif=exif)
        url = self.upload(stream.getvalue(), self.room.pk).json()["url"]
        self.assertTrue(url.endswith(".jpeg"))
        with default_storage.open(url.removeprefix("/media/")) as file:
            with Image.open(file) as result:
                self.assertEqual(result.size, (10, 12))
                self.assertFalse(result.getexif())

    def test_reject_invalid_animated_and_oversized_images(self):
        self.assertEqual(self.upload(b"not a png").status_code, 400)
        self.assertEqual(self.upload(b"x" * (5 * 1024 * 1024 + 1)).status_code, 400)
        f = BytesIO()
        Image.new("RGB", (8, 8)).save(
            f, "PNG", save_all=True, append_images=[Image.new("RGB", (8, 8), "red")]
        )
        self.assertEqual(self.upload(f.getvalue()).status_code, 400)

    def test_webp_is_readable_by_existing_moderation(self):
        stream = BytesIO()
        Image.new("RGB", (12, 10)).save(stream, "WEBP")
        url = self.upload(stream.getvalue()).json()["url"]
        data, content_type = read_uploaded_moderation_image(url)
        self.assertEqual(content_type, "image/webp")
        with Image.open(BytesIO(data)) as image:
            self.assertEqual(image.format, "WEBP")

    def test_permission_is_rechecked_after_upload(self):
        stream = BytesIO()
        Image.new("RGB", (12, 10)).save(stream, "PNG")
        url = self.upload(stream.getvalue(), self.room.pk).json()["url"]
        self.room.archived_at = timezone.now()
        self.room.save(update_fields=["archived_at"])
        self.assertEqual(self.post(f"![]({url})", self.room.pk).status_code, 403)
        self.assertEqual(self.upload(stream.getvalue(), self.room.pk).status_code, 403)
        self.assertFalse(Message.objects.filter(room=self.room).exists())

    def test_non_member_cannot_upload(self):
        room = Room.objects.create(room_type=Room.Type.GROUP, name="Elsewhere")
        self.assertEqual(self.upload(b"invalid", room.pk).status_code, 403)

    def test_count_and_text_limits(self):
        image = f"![]({image_prefix()}{'a'*32}.png)"
        for body, room in [
            ("a" * 201 + image, ""),
            ("a" * 200 + "![](https://example.org/picture.png)", ""),
            ("a" * 200 + image.replace("![]", "![caption]"), ""),
            (image * 3, ""),
            (image * 5, self.room.pk),
            ("a" * 5001 + image, self.room.pk),
        ]:
            self.assertEqual(self.post(body, room).status_code, 400)
        self.assertEqual(
            self.post("a" * 5000 + image * 4, self.room.pk).status_code, 200
        )
