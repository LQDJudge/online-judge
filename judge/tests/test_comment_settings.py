from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from bs4 import BeautifulSoup

from judge.forms import (
    BlogPostEditForm,
    OrganizationAdminBlogForm,
    OrganizationBlogForm,
)
from judge.models import BlogPost, Comment, CommentLock, Contest, ContestParticipation
from judge.tests.test_blog_edit import BlogEditBase
from judge.utils.feed.items import FeedItem
from judge.utils.feed.pools import CommentPool
from judge.utils.voting import make_vote_token


class CommentSettingsTests(BlogEditBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.post = self._make_post(authors=[self.author_profile])
        self.target = {
            "content_type_id": ContentType.objects.get_for_model(BlogPost).id,
            "object_id": self.post.pk,
        }
        self.comment = Comment.objects.create(
            **self.target, author=self.other_profile, body="Preserved comment"
        )
        self.reply = Comment.objects.create(
            **self.target,
            author=self.author_profile,
            body="Nested reply",
            parent=self.comment
        )

    def test_restricted_participant_cannot_edit_an_existing_comment(self):
        now = timezone.now()
        contest = Contest.objects.create(
            key="lockedcomments",
            name="Restricted comments",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            use_clarifications=True,
            is_visible=True,
        )
        self.other_profile.current_contest = ContestParticipation.objects.create(
            user=self.other_profile,
            contest=contest,
            real_start=now,
            virtual=ContestParticipation.LIVE,
        )
        self.other_profile.save(update_fields=["current_contest"])
        self.client.force_login(self.other_user)
        response = self.client.post(
            reverse("comment_edit_ajax", args=[self.comment.pk]), {"body": "edited"}
        )
        self.assertEqual(response.status_code, 404)
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.body, "Preserved comment")

    def change_mode(self, mode):
        data = {
            "title": self.post.title,
            "content": self.post.content,
            "visible": "on",
            "authors": [self.author_profile.pk],
        }
        if mode:
            data["comment_mode"] = mode
        return self.client.post(self._edit_url(self.post), data)

    def test_blog_comments_follow_sticky_or_last_available_setting(self):
        for form, previous in (
            (BlogPostEditForm(instance=self.post, is_admin=True), "sticky"),
            (BlogPostEditForm(instance=self.post), "visible"),
            (OrganizationAdminBlogForm(), "sticky"),
            (OrganizationBlogForm(), "title"),
        ):
            with self.subTest(form=type(form).__name__, previous=previous):
                fields = list(form.fields)
                self.assertEqual(fields[fields.index(previous) + 1], "comment_mode")

    def test_blog_editor_uses_compact_comment_control_with_inline_help(self):
        self.client.force_login(self.author_user)
        response = self.client.get(self._edit_url(self.post))
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, "html.parser")
        self.assertEqual(len(soup.select('select[name="comment_mode"]')), 1)
        row = soup.select_one(".comment-mode-row")
        self.assertIsNotNone(row.select_one("select.django-select2"))
        button = row.select_one('button[type="button"][data-field-help-button]')
        panel = row.select_one('[role="note"][hidden]')
        self.assertEqual(button["aria-controls"], panel["id"])
        self.assertTrue(panel.get_text(strip=True))
        self.assertEqual(len(soup.select('script[src*="widgets/field_help"]')), 1)

    def test_only_editors_can_change_mode_and_missing_field_preserves_it(self):
        self.client.force_login(self.other_user)
        self.assertEqual(self.change_mode("disabled").status_code, 403)
        self.assertFalse(CommentLock.objects.exists())
        self.client.force_login(self.author_user)
        self.assertContains(
            self.client.get(self._edit_url(self.post)), 'name="comment_mode"'
        )
        self.assertEqual(self.change_mode("disabled").status_code, 302)
        self.assertEqual(self.change_mode(None).status_code, 302)
        self.assertEqual(CommentLock.mode_for(**self.target), "disabled")
        self.client.force_login(self.super_user)
        self.assertEqual(self.change_mode("read_only").status_code, 302)
        self.assertEqual(CommentLock.objects.get(**self.target).mode, "read_only")
        self.assertEqual(self.change_mode("enabled").status_code, 302)
        self.assertFalse(CommentLock.objects.exists())

    def test_create_with_mode_and_deferred_save(self):
        form = OrganizationBlogForm(
            data={
                "title": "Post",
                "content": "Text",
                "comment_mode": "disabled",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        post = form.save(commit=False)
        self.assertFalse(CommentLock.objects.exists())
        post.save()
        form.save_m2m()
        self.assertEqual(
            CommentLock.mode_for(self.target["content_type_id"], post.pk), "disabled"
        )
        self.assertIsNone(CommentLock.mode_for(**self.target))

    def test_disabled_hides_warm_threads_and_reopening_restores_them(self):
        url = reverse("get_comments")
        replies = reverse("comment_get_replies")
        self.assertContains(self.client.get(url, self.target), self.comment.body)
        self.assertContains(
            self.client.get(replies, {"id": self.comment.pk}), self.reply.body
        )
        lock = CommentLock.objects.create(**self.target, mode="disabled")
        for user in (None, self.author_user, self.other_user):
            if user:
                self.client.force_login(user)
            self.assertNotContains(
                self.client.get(self.post.get_absolute_url()), 'id="comments"'
            )
            for endpoint, params in [
                (url, self.target),
                (url, {**self.target, "compact": 1, "target_comment": self.reply.pk}),
                (replies, {"id": self.comment.pk}),
                (reverse("comment_content", args=[self.comment.pk]), {}),
                (reverse("comment_revision_ajax", args=[self.comment.pk]), {}),
            ]:
                self.assertEqual(self.client.get(endpoint, params).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse("comment_edit_ajax", args=[self.comment.pk])
            ).status_code,
            404,
        )
        self.assertNotIn(self.comment, Comment.most_recent(self.other_user, n=10))
        self.client.force_login(self.super_user)
        self.assertContains(self.client.get(url, self.target), self.comment.body)
        lock.delete()
        self.client.logout()
        self.assertContains(
            self.client.get(replies, {"id": self.comment.pk}), self.reply.body
        )
        self.assertContains(self.client.get(url, self.target), self.comment.body)

    def test_disabled_removes_feed_counts_and_cached_activity(self):
        self.client.force_login(self.other_user)
        url = reverse("blog_post_list")
        params = {"only_content": "1", "page": "1"}
        self.assertContains(self.client.get(url, params), "actionbar-comment-count")
        request = RequestFactory().get("/")
        request.user = self.other_user
        request.profile = self.other_profile
        pool = CommentPool(request)
        item = FeedItem(
            FeedItem.COMMENT,
            {},
            content_key=(self.comment.content_type_id, self.post.pk),
        )
        cache.set(pool._cache_key, [item])
        CommentLock.objects.create(**self.target, mode="disabled")
        self.assertNotContains(self.client.get(url, params), "actionbar-comment-count")
        self.assertEqual(pool.get(0, 10), [])
        self.post.delete()
        self.assertFalse(CommentLock.objects.exists())

    def test_read_only_keeps_content_without_controls(self):
        CommentLock.objects.create(**self.target, mode="read_only")
        self.client.force_login(self.other_user)
        for compact in (0, 1):
            response = self.client.get(
                reverse("get_comments"), {**self.target, "compact": compact}
            )
            self.assertContains(response, self.comment.body)
            for control in (
                "action-link reply-link",
                "action-link edit-link",
                "javascript:comment_upvote(",
                'class="inline-new-comment-container"',
            ):
                self.assertNotContains(response, control)
        self.assertContains(
            self.client.get(reverse("comment_get_replies"), {"id": self.comment.pk}),
            self.reply.body,
        )
        self.assertEqual(
            self.client.post(
                reverse("comment_edit_ajax", args=[self.comment.pk]), {"body": "edited"}
            ).status_code,
            404,
        )

    def test_no_write_or_vote_even_with_contest_override(self):
        self.author_user.is_staff = True
        self.author_user.save()
        for mode in CommentLock.Mode.values:
            CommentLock.objects.update_or_create(**self.target, defaults={"mode": mode})
            for user in (self.author_user, self.super_user):
                self.client.force_login(user)
                for parent in ("", self.comment.pk):
                    response = self.client.post(
                        reverse("comment_post"),
                        {
                            **self.target,
                            "parent": parent,
                            "body": "New comment",
                        },
                    )
                    self.assertEqual(response.status_code, 403)
                token = make_vote_token(user.profile, "comment", self.comment.pk)
                self.assertEqual(
                    self.client.post(
                        reverse("comment_upvote"), {"token": token}
                    ).status_code,
                    403,
                )
        self.assertEqual(Comment.objects.filter(**self.target).count(), 2)

    def test_admin_edits_on_object_and_inspects_lock_list(self):
        self.client.force_login(self.super_user)
        CommentLock.objects.create(**self.target, mode="disabled")
        response = self.client.get(
            reverse("admin:judge_blogpost_change", args=[self.post.pk])
        )
        self.assertContains(response, 'name="comment_mode"')
        self.assertContains(response, 'value="disabled" selected')
        listing = self.client.get(reverse("admin:judge_commentlock_changelist"))
        self.assertEqual(listing.status_code, 200)
        self.assertNotContains(listing, 'class="addlink"')
