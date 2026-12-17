import hashlib
import itertools

from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.db.models import CASCADE, Q
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from mptt.fields import TreeForeignKey
from mptt.models import MPTTModel
from reversion.models import Version

from judge.caching import CacheableModel, cache_wrapper
from judge.moderation_status import MuseStatus
from judge.models.contest import Contest
from judge.models.interface import BlogPost
from judge.models.problem import Problem, Solution
from judge.models.problem_review import ProblemReviewRun
from judge.models.profile import Profile


def _batch_accessible_problem_ids(problem_ids, profile):
    """Return subset of problem_ids that profile can access. Single query."""
    if not problem_ids:
        return set()
    qs = Problem.objects.filter(id__in=problem_ids)
    if not profile:
        return set(
            qs.filter(is_public=True, is_organization_private=False).values_list(
                "id", flat=True
            )
        )
    user_org_ids = profile.get_content_organizations().values("pk")
    return set(
        qs.filter(
            Q(is_public=True, is_organization_private=False)
            | Q(is_public=True, organizations__in=user_org_ids)
            | Q(authors=profile)
            | Q(curators=profile)
            | Q(testers=profile)
        )
        .distinct()
        .values_list("id", flat=True)
    )


def _batch_accessible_contest_ids(contest_ids, profile):
    """Return subset of contest_ids that profile can access. Single query."""
    if not contest_ids:
        return set()
    qs = Contest.objects.filter(id__in=contest_ids)
    if not profile:
        return set(
            qs.filter(
                is_visible=True, is_private=False, is_organization_private=False
            ).values_list("id", flat=True)
        )
    user_org_ids = profile.get_content_organizations().values("pk")
    return set(
        qs.filter(
            Q(is_visible=True, is_private=False, is_organization_private=False)
            | Q(
                is_visible=True,
                is_organization_private=True,
                organizations__in=user_org_ids,
            )
            | Q(authors=profile)
            | Q(curators=profile)
            | Q(testers=profile)
        )
        .distinct()
        .values_list("id", flat=True)
    )


def _batch_accessible_blog_ids(blog_ids, profile):
    """Return subset of blog_ids that profile can access. Single query."""
    if not blog_ids:
        return set()
    now = timezone.now()
    qs = BlogPost.objects.filter(id__in=blog_ids, visible=True, publish_on__lte=now)
    if not profile:
        return set(
            qs.filter(Q(is_organization_private=False) | Q(organizations__is_open=True))
            .distinct()
            .values_list("id", flat=True)
        )
    user_org_ids = profile.get_content_organizations().values("pk")
    return set(
        qs.filter(
            Q(is_organization_private=False)
            | Q(organizations__is_open=True)
            | Q(organizations__in=user_org_ids)
            | Q(authors=profile)
        )
        .distinct()
        .values_list("id", flat=True)
    )


__all__ = [
    "Comment",
    "CommentModerationLog",
    "CommentLock",
    "CommentVote",
    "Notification",
    "get_comment_moderation_hash",
    "get_comment_context_details",
    "get_temporary_comment_mute_duration_days",
    "get_visible_comment_count",
    "get_visible_top_level_comment_count",
    "get_user_vote_on_comment",
    "get_visible_reply_count",
    "get_top_level_comment_ids",
    "get_reply_ids",
    "hide_comment_for_moderation",
    "mute_comment_author",
]

COMMENT_TEMP_MUTE_CAP_DAYS = 30


def _comment_target_url(link, comment_id):
    if not link:
        return ""
    return "%s?target_comment=%d#comment-%d" % (link, comment_id, comment_id)


def get_comment_context_details(comments):
    comments = list(comments)
    details = {}
    ids_by_content_type = {}

    for comment in comments:
        ids_by_content_type.setdefault(comment.content_type_id, set()).add(
            comment.object_id
        )

    problem_ct = ContentType.objects.get_for_model(Problem)
    contest_ct = ContentType.objects.get_for_model(Contest)
    blog_ct = ContentType.objects.get_for_model(BlogPost)
    solution_ct = ContentType.objects.get_for_model(Solution)
    review_run_ct = ContentType.objects.get_for_model(ProblemReviewRun)

    problem_details = {}
    if problem_ct.id in ids_by_content_type:
        for problem in Problem.objects.filter(
            id__in=ids_by_content_type[problem_ct.id]
        ).values("id", "name", "code"):
            problem_details[problem["id"]] = {
                "title": problem["name"],
                "prompt_label": "Problem: %s" % problem["name"],
                "link": reverse("problem_detail", args=(problem["code"],)),
            }

    contest_details = {}
    if contest_ct.id in ids_by_content_type:
        for contest in Contest.objects.filter(
            id__in=ids_by_content_type[contest_ct.id]
        ).values("id", "name", "key"):
            contest_details[contest["id"]] = {
                "title": contest["name"],
                "prompt_label": "Contest: %s" % contest["name"],
                "link": reverse("contest_view", args=(contest["key"],)),
            }

    blog_details = {}
    if blog_ct.id in ids_by_content_type:
        for blog in BlogPost.objects.filter(
            id__in=ids_by_content_type[blog_ct.id]
        ).values("id", "title", "slug"):
            blog_details[blog["id"]] = {
                "title": blog["title"],
                "prompt_label": "Post: %s" % blog["title"],
                "link": reverse("blog_post", args=(blog["id"], blog["slug"])),
            }

    solution_details = {}
    if solution_ct.id in ids_by_content_type:
        solutions = (
            Solution.objects.filter(id__in=ids_by_content_type[solution_ct.id])
            .select_related("problem")
            .only("id", "problem__name", "problem__code")
        )
        for solution in solutions:
            title = _("Editorial for ") + solution.problem.name
            solution_details[solution.id] = {
                "title": title,
                "prompt_label": "Editorial: %s" % solution.problem.name,
                "link": reverse("problem_editorial", args=(solution.problem.code,)),
            }

    review_run_details = {}
    if review_run_ct.id in ids_by_content_type:
        runs = (
            ProblemReviewRun.objects.filter(
                id__in=ids_by_content_type[review_run_ct.id]
            )
            .select_related("problem")
            .only("id", "problem__name", "problem__code")
        )
        for run in runs:
            title = run.problem.name + " — " + _("Review")
            review_run_details[run.id] = {
                "title": title,
                "prompt_label": "Review: %s" % run.problem.name,
                "link": reverse("problem_review_dashboard", args=(run.problem.code,)),
            }

    detail_sources = {
        problem_ct.id: problem_details,
        contest_ct.id: contest_details,
        blog_ct.id: blog_details,
        solution_ct.id: solution_details,
        review_run_ct.id: review_run_details,
    }

    for comment in comments:
        detail = detail_sources.get(comment.content_type_id, {}).get(comment.object_id)
        if detail:
            details[comment.id] = {
                "title": detail["title"],
                "prompt_label": detail["prompt_label"],
                "url": _comment_target_url(detail["link"], comment.id),
            }
        else:
            fallback = "%s #%s" % (comment.content_type.model, comment.object_id)
            details[comment.id] = {
                "title": fallback,
                "prompt_label": fallback,
                "url": "",
            }

    return details


class VersionRelation(GenericRelation):
    def __init__(self):
        super(VersionRelation, self).__init__(Version, object_id_field="object_id")

    def get_extra_restriction(self, where_class, alias, remote_alias):
        cond = super(VersionRelation, self).get_extra_restriction(
            where_class, alias, remote_alias
        )
        field = self.remote_field.model._meta.get_field("db")
        lookup = field.get_lookup("exact")(field.get_col(remote_alias), "default")
        cond.add(lookup, "AND")
        return cond


class Comment(CacheableModel, MPTTModel):
    author = models.ForeignKey(Profile, verbose_name=_("commenter"), on_delete=CASCADE)
    time = models.DateTimeField(verbose_name=_("posted time"), auto_now_add=True)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    linked_object = GenericForeignKey("content_type", "object_id")
    score = models.IntegerField(verbose_name=_("votes"), default=0)
    body = models.TextField(verbose_name=_("body of comment"), max_length=8192)
    hidden = models.BooleanField(verbose_name=_("hide the comment"), default=0)
    parent = TreeForeignKey(
        "self",
        verbose_name=_("parent"),
        null=True,
        blank=True,
        related_name="replies",
        on_delete=CASCADE,
    )
    revision_count = models.PositiveIntegerField(default=1)

    versions = VersionRelation()

    class Meta:
        verbose_name = _("comment")
        verbose_name_plural = _("comments")
        indexes = [
            models.Index(fields=["content_type", "object_id", "hidden"]),
            models.Index(
                fields=["tree_id", "lft"], name="judge_comment_tree_id_lft_idx"
            ),
        ]

    class MPTTMeta:
        order_insertion_by = ["-time"]

    # CacheableModel implementation
    @classmethod
    def get_cached_dict(cls, comment_id):
        return _get_comment(comment_id)

    @classmethod
    def dirty_cache(cls, *ids):
        id_list = [(id,) for id in ids]
        _get_comment.dirty_multi(id_list)

    @classmethod
    def get_cached_instances(cls, *ids):
        """
        Batch retrieve Comment instances with cached data.

        Returns Comment instances. CacheableModel handles field access via cache.
        Also prefills L0 cache for reply counts and author profiles.
        """
        if not ids:
            return []

        # Prefill L0 cache for comments, reply counts
        cached_results = _get_comment.batch([(id,) for id in ids])
        get_visible_reply_count.batch([(id,) for id in ids])

        # Collect author IDs and create instances
        author_ids = set()
        instances = []
        for comment_id, result in zip(ids, cached_results):
            if result is None:
                continue
            instance = cls(id=comment_id)
            instance._cached_dict = result
            instances.append(instance)
            if result.get("author_id"):
                author_ids.add(result["author_id"])

        # Prefill author profile cache
        if author_ids:
            from judge.models.profile import _get_profile

            _get_profile.batch([(aid,) for aid in author_ids])

        return instances

    @classmethod
    def prefill_vote_cache(cls, profile_id, comment_ids):
        """Prefill L0 cache for user votes on comments."""
        if profile_id and comment_ids:
            get_user_vote_on_comment.batch([(profile_id, cid) for cid in comment_ids])

    @property
    def count_replies(self):
        """Get visible reply count from cache."""
        return get_visible_reply_count(self.id)

    def get_vote_score(self, profile_id):
        """Get user's vote on this comment from cache."""
        if not profile_id:
            return 0
        return get_user_vote_on_comment(profile_id, self.id)

    # Getter methods for cached fields
    def get_body(self):
        return self.get_cached_value("body", "")

    def get_score(self):
        return self.get_cached_value("score", 0)

    def get_author_id(self):
        return self.get_cached_value("author_id")

    def get_hidden(self):
        return self.get_cached_value("hidden", False)

    def get_content_type_id(self):
        return self.get_cached_value("content_type_id")

    def get_object_id(self):
        return self.get_cached_value("object_id")

    def get_parent_id(self):
        return self.get_cached_value("parent_id")

    def get_revision_count(self):
        return self.get_cached_value("revision_count", 1)

    def get_time(self):
        """Return time as datetime object from cached ISO string."""
        from django.utils.dateparse import parse_datetime

        time_str = self.get_cached_value("time")
        if time_str:
            return parse_datetime(time_str)
        return None

    def get_reply_count(self):
        """Get visible reply count using cached function."""
        return get_visible_reply_count(self.id)

    @classmethod
    def filter_accessible(cls, queryset, user, n=None, batch=None):
        """
        Filter a queryset of comments to only include those with accessible linked objects.
        Uses batch queries per content type instead of per-object checks.
        """
        queryset = CommentLock.visible_comments(queryset)
        if n is None or n == -1:
            n = queryset.count()
        if user.is_superuser:
            return list(queryset[:n])
        if batch is None:
            batch = 2 * n

        problem_ct = ContentType.objects.get_for_model(Problem)
        contest_ct = ContentType.objects.get_for_model(Contest)
        blog_ct = ContentType.objects.get_for_model(BlogPost)
        solution_ct = ContentType.objects.get_for_model(Solution)
        review_run_ct = ContentType.objects.get_for_model(ProblemReviewRun)

        output = []
        for i in itertools.count(0):
            chunk = list(queryset[i * batch : i * batch + batch])
            if not chunk:
                break

            # Collect object IDs per content type
            ids_by_ct = {}
            for comment in chunk:
                ids_by_ct.setdefault(comment.content_type_id, set()).add(
                    comment.object_id
                )

            # Batch check accessibility per content type
            accessible = set()

            profile = user.profile if user.is_authenticated else None

            if problem_ct.id in ids_by_ct:
                pids = ids_by_ct[problem_ct.id]
                for pid in _batch_accessible_problem_ids(pids, profile):
                    accessible.add((problem_ct.id, pid))

            if contest_ct.id in ids_by_ct:
                cids = ids_by_ct[contest_ct.id]
                for cid in _batch_accessible_contest_ids(cids, profile):
                    accessible.add((contest_ct.id, cid))

            if blog_ct.id in ids_by_ct:
                bids = ids_by_ct[blog_ct.id]
                for bid in _batch_accessible_blog_ids(bids, profile):
                    accessible.add((blog_ct.id, bid))

            # Solutions: public + published
            if solution_ct.id in ids_by_ct:
                sids = ids_by_ct[solution_ct.id]
                accessible_solutions = set(
                    Solution.objects.filter(
                        id__in=sids,
                        is_public=True,
                        publish_on__lte=timezone.now(),
                    ).values_list("id", flat=True)
                )
                for sid in accessible_solutions:
                    accessible.add((solution_ct.id, sid))

            # ProblemReviewRun comments are private to the problem's editors
            # (authors/curators). If we silently dropped them (the prior
            # default-deny behavior), correctness held but the intent wasn't
            # explicit — a future contributor extending this method might
            # misread the silence as "no need to handle." Make the editor
            # check explicit so the access rule is searchable + grep-able.
            if review_run_ct.id in ids_by_ct:
                rrids = ids_by_ct[review_run_ct.id]
                if profile is not None:
                    accessible_run_ids = set(
                        ProblemReviewRun.objects.filter(
                            id__in=rrids,
                        )
                        .filter(
                            Q(problem__authors=profile) | Q(problem__curators=profile),
                        )
                        .values_list("id", flat=True)
                        .distinct()
                    )
                    for rrid in accessible_run_ids:
                        accessible.add((review_run_ct.id, rrid))

            for comment in chunk:
                key = (comment.content_type_id, comment.object_id)
                if key in accessible:
                    output.append(comment)
                if len(output) >= n:
                    return output

        return output

    @classmethod
    def most_recent(cls, user, organization=None, n=None):
        """
        Get most recent accessible comments.
        Uses batch accessibility checks (one query per content type per batch).
        Does NOT prefetch linked_object — caller should do that if needed.
        """
        if user.is_authenticated and user.is_superuser:
            return list(
                CommentLock.visible_comments(cls.objects.filter(hidden=False))
                .order_by("-time")
                .select_related("content_type")[:n]
            )

        queryset = (
            cls.objects.filter(hidden=False)
            .order_by("-time")
            .select_related("content_type")
        )

        if organization:
            queryset = queryset.filter(author__in=organization.members.all())

        return cls.filter_accessible(queryset, user, n=n)

    @cached_property
    def get_replies(self):
        query = Comment.filter(parent=self)
        return len(query)

    @cached_property
    def page_title(self):
        linked_obj = self.linked_object
        if isinstance(linked_obj, Problem):
            return linked_obj.name
        elif isinstance(linked_obj, Contest):
            return linked_obj.name
        elif isinstance(linked_obj, Solution):
            return _("Editorial for ") + linked_obj.problem.name
        elif isinstance(linked_obj, BlogPost):
            return linked_obj.title
        elif isinstance(linked_obj, ProblemReviewRun):
            return linked_obj.problem.name + " — " + _("Review")

    @cached_property
    def link(self):
        linked_obj = self.linked_object
        if isinstance(linked_obj, Problem):
            return reverse("problem_detail", args=(linked_obj.code,))
        elif isinstance(linked_obj, Contest):
            return reverse("contest_view", args=(linked_obj.key,))
        elif isinstance(linked_obj, Solution):
            return reverse("problem_editorial", args=(linked_obj.problem.code,))
        elif isinstance(linked_obj, BlogPost):
            return reverse(
                "blog_post",
                args=(
                    self.object_id,
                    linked_obj.slug,
                ),
            )
        elif isinstance(linked_obj, ProblemReviewRun):
            return reverse("problem_review_dashboard", args=(linked_obj.problem.code,))

    def get_absolute_url(self):
        return "%s?target_comment=%d#comment-%d" % (self.link, self.id, self.id)

    @classmethod
    def dirty_count_cache(cls, content_type_id, object_id):
        """Invalidate comment count caches for an object."""
        get_visible_comment_count.dirty(content_type_id, object_id)
        get_visible_top_level_comment_count.dirty(content_type_id, object_id)

    @classmethod
    def dirty_list_cache(cls, content_type_id, object_id, parent_id=None):
        """Invalidate comment list caches for an object."""
        # Dirty all sort combinations for top-level comments
        for sort_by in ("time", "score"):
            for sort_order in ("asc", "desc"):
                get_top_level_comment_ids.dirty(
                    content_type_id, object_id, sort_by, sort_order
                )
        # If this is a reply, also dirty the parent's reply list and count cache
        if parent_id:
            for sort_order in ("asc", "desc"):
                get_reply_ids.dirty(parent_id, sort_order)
            get_visible_reply_count.dirty(parent_id)

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        super().save(*args, **kwargs)
        if is_new:
            self.dirty_count_cache(self.content_type_id, self.object_id)
            self.dirty_list_cache(self.content_type_id, self.object_id, self.parent_id)

    def delete(self, *args, **kwargs):
        content_type_id = self.content_type_id
        object_id = self.object_id
        parent_id = self.parent_id
        super().delete(*args, **kwargs)
        self.dirty_count_cache(content_type_id, object_id)
        self.dirty_list_cache(content_type_id, object_id, parent_id)


class CommentModerationLog(models.Model):
    ACTION_KEEP = "keep"
    ACTION_HIDE = "hide"
    ACTION_REVIEW = "review"
    ACTION_MUTE_TEMP = "mute_temp"
    ACTION_MUTE_PERM = "mute_perm"

    ACTIONS = (
        (ACTION_KEEP, _("Keep")),
        (ACTION_HIDE, _("Hide Comment")),
        (ACTION_REVIEW, _("Needs Review")),
        (ACTION_MUTE_TEMP, _("Temporarily Mute User")),
        (ACTION_MUTE_PERM, _("Permanently Mute User")),
    )

    comment = models.ForeignKey(
        Comment, on_delete=CASCADE, related_name="moderation_logs"
    )
    action = models.CharField(max_length=20, choices=ACTIONS)
    reason = models.TextField(blank=True)
    content_hash = models.CharField(max_length=64, db_index=True)
    muse_status = models.CharField(
        max_length=20,
        choices=MuseStatus.choices,
        default=MuseStatus.NONE,
        db_index=True,
    )
    muse_retry_after = models.DateTimeField(null=True, blank=True, db_index=True)
    is_automated = models.BooleanField(default=False)
    moderator = models.ForeignKey(
        Profile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="comment_moderation_actions",
    )
    mute_until = models.DateTimeField(null=True, blank=True)
    mute_duration_days = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["comment", "content_hash"]),
            models.Index(fields=["action", "created_at"]),
        ]
        verbose_name = _("comment moderation log")
        verbose_name_plural = _("comment moderation logs")

    def __str__(self):
        return "%s - Comment #%s - %s" % (
            self.get_action_display(),
            self.comment_id,
            self.created_at,
        )

    @classmethod
    def log_action(
        cls,
        comment,
        action,
        reason="",
        is_automated=False,
        moderator=None,
        mute_until=None,
        mute_duration_days=None,
        muse_status=MuseStatus.NONE,
        content_hash=None,
    ):
        return cls.objects.create(
            comment=comment,
            action=action,
            reason=reason,
            is_automated=is_automated,
            moderator=moderator,
            mute_until=mute_until,
            mute_duration_days=mute_duration_days,
            muse_status=muse_status,
            content_hash=content_hash or get_comment_moderation_hash(comment),
        )


def get_comment_moderation_hash(comment):
    return hashlib.sha256((comment.body or "").encode("utf-8")).hexdigest()


def _notify_comment_hidden(comment, reason="", is_automated=False, moderator=None):
    from judge.models.notification import Notification, NotificationCategory

    if not comment.author_id:
        return

    html_link = format_html(
        '<a href="{}">{}</a>',
        comment.get_absolute_url(),
        comment.page_title or _("comment"),
    )
    if reason:
        html_link = format_html(
            "{}<br>{}", html_link, _("Reason: %(reason)s") % {"reason": reason}
        )
    Notification.objects.create_notification(
        owner=comment.author,
        category=NotificationCategory.HIDE_COMMENT,
        html_link=html_link,
        author=None if is_automated else moderator,
        deduplicate=False,
    )


def _notify_comment_mute(profile, mute_until=None, reason=""):
    from judge.models.notification import Notification, NotificationCategory

    if mute_until:
        until = timezone.localtime(mute_until).strftime("%Y-%m-%d %H:%M")
        summary = _("Your chat access has been muted until %(until)s.") % {
            "until": until
        }
    else:
        until = ""
        summary = _("Your chat access has been muted permanently.")

    if reason:
        reason_text = _("Reason: %(reason)s") % {"reason": reason}
        html_link = format_html("{}<br>{}", summary, reason_text)
    else:
        html_link = summary

    Notification.objects.create_notification(
        owner=profile,
        category=NotificationCategory.CHAT_MUTE,
        html_link=html_link,
        author=None,
        extra_data={
            "type": "chat_mute_notice",
            "mute_until": until,
            "reason": reason,
        },
        deduplicate=False,
    )


def hide_comment_for_moderation(
    comment,
    reason="",
    is_automated=False,
    moderator=None,
    log_action=True,
    action=CommentModerationLog.ACTION_HIDE,
):
    hidden_comment_ids = list(
        comment.get_descendants(include_self=True).values_list("id", flat=True)
    )
    comment.get_descendants(include_self=True).update(hidden=True)

    Comment.dirty_count_cache(comment.content_type_id, comment.object_id)
    Comment.dirty_cache(*hidden_comment_ids)
    Comment.dirty_list_cache(
        comment.content_type_id, comment.object_id, comment.parent_id
    )

    if log_action:
        CommentModerationLog.log_action(
            comment=comment,
            action=action,
            reason=reason,
            is_automated=is_automated,
            moderator=moderator,
        )

    _notify_comment_hidden(
        comment, reason=reason, is_automated=is_automated, moderator=moderator
    )


def get_temporary_comment_mute_duration_days(profile):
    previous_mutes = CommentModerationLog.objects.filter(
        comment__author=profile,
        action=CommentModerationLog.ACTION_MUTE_TEMP,
    ).count()
    return min(previous_mutes + 1, COMMENT_TEMP_MUTE_CAP_DAYS)


def mute_comment_author(
    comment,
    reason="",
    is_automated=False,
    moderator=None,
    mute_type="permanent",
    log_action=True,
):
    now = timezone.now()
    mute_until = None
    duration_days = None
    action = CommentModerationLog.ACTION_MUTE_PERM

    if mute_type == "temporary":
        duration_days = get_temporary_comment_mute_duration_days(comment.author)
        base_time = comment.author.mute_until or now
        if base_time < now:
            base_time = now
        mute_until = base_time + timezone.timedelta(days=duration_days)
        action = CommentModerationLog.ACTION_MUTE_TEMP

    comment.author.mute = True
    comment.author.mute_until = mute_until
    comment.author.mute_reason = reason
    comment.author.save(update_fields=["mute", "mute_until", "mute_reason"])
    Profile.dirty_cache(comment.author_id)

    hide_comment_for_moderation(
        comment,
        reason=reason,
        is_automated=is_automated,
        moderator=moderator,
        log_action=False,
    )
    if log_action:
        CommentModerationLog.log_action(
            comment=comment,
            action=action,
            reason=reason,
            is_automated=is_automated,
            moderator=moderator,
            mute_until=mute_until,
            mute_duration_days=duration_days,
        )
    _notify_comment_mute(comment.author, mute_until=mute_until, reason=reason)
    return {
        "action": action,
        "mute_until": mute_until,
        "mute_duration_days": duration_days,
    }


class CommentVote(models.Model):
    voter = models.ForeignKey(Profile, related_name="voted_comments", on_delete=CASCADE)
    comment = models.ForeignKey(Comment, related_name="votes", on_delete=CASCADE)
    score = models.IntegerField()

    class Meta:
        unique_together = ["voter", "comment"]
        verbose_name = _("comment vote")
        verbose_name_plural = _("comment votes")


class CommentLock(models.Model):
    class Mode(models.TextChoices):
        READ_ONLY = "read_only", _("Read-only")
        DISABLED = "disabled", _("Disabled")

    content_type = models.ForeignKey(ContentType, on_delete=CASCADE, null=True)
    object_id = models.PositiveIntegerField(null=True)
    mode = models.CharField(max_length=10, choices=Mode.choices, blank=True)

    # Deprecated string key. Legacy rows have no generic target.
    page = models.CharField(
        max_length=30,
        verbose_name=_("associated page"),
        db_index=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("content_type", "object_id"), name="unique_comment_lock_target"
            )
        ]
        permissions = (("override_comment_lock", _("Override comment lock")),)

    def __str__(self):
        return self.page or f"{self.content_type_id}/{self.object_id}: {self.mode}"

    @classmethod
    def mode_for(cls, content_type_id, object_id):
        return (
            cls.objects.filter(content_type_id=content_type_id, object_id=object_id)
            .values_list("mode", flat=True)
            .first()
        )

    @classmethod
    def visible_comments(cls, queryset):
        disabled = cls.objects.filter(
            content_type_id=models.OuterRef("content_type_id"),
            object_id=models.OuterRef("object_id"),
            mode=cls.Mode.DISABLED,
        )
        return queryset.filter(~models.Exists(disabled))


@cache_wrapper(
    prefix="disabled_comment_targets", timeout=300, transaction_sensitive=True
)
def disabled_comment_targets(content_type_id):
    """One lookup per content type for feed cards. Access checks use the DB."""
    return set(
        CommentLock.objects.filter(
            content_type_id=content_type_id, mode=CommentLock.Mode.DISABLED
        ).values_list("object_id", flat=True)
    )


@receiver(post_save, sender=CommentLock)
@receiver(post_delete, sender=CommentLock)
def invalidate_comment_targets(sender, instance, **kwargs):
    content_type_id = instance.content_type_id
    disabled_comment_targets.dirty(content_type_id)
    transaction.on_commit(lambda: disabled_comment_targets.dirty(content_type_id))


@cache_wrapper(prefix="gcc2")
def get_visible_comment_count(content_type_id, object_id):
    """Get count of visible comments for an object."""
    return Comment.objects.filter(
        content_type_id=content_type_id, object_id=object_id, hidden=False
    ).count()


@cache_wrapper(prefix="gvtlcc2")
def get_visible_top_level_comment_count(content_type_id, object_id):
    """Get count of visible top-level comments."""
    return Comment.objects.filter(
        content_type_id=content_type_id, object_id=object_id, parent=None, hidden=False
    ).count()


def _get_user_vote_on_comment_batch(args_list):
    """Batch fetch user votes on comments."""
    if not args_list:
        return []

    # All args should have the same profile_id (typical use case)
    # But handle mixed profile_ids just in case
    profile_ids = set(args[0] for args in args_list)
    comment_ids = [args[1] for args in args_list]

    # Fetch all votes for these profile/comment pairs
    votes = CommentVote.objects.filter(
        voter_id__in=profile_ids, comment_id__in=comment_ids
    ).values_list("voter_id", "comment_id", "score")

    # Build lookup dict: (profile_id, comment_id) -> score
    vote_dict = {(v[0], v[1]): v[2] for v in votes}

    # Return results in order, defaulting to 0
    return [vote_dict.get((args[0], args[1]), 0) for args in args_list]


@cache_wrapper(prefix="ucvs2", batch_fn=_get_user_vote_on_comment_batch)
def get_user_vote_on_comment(profile_id, comment_id):
    """Get a user's vote score on a comment (0 if not voted)."""
    try:
        return CommentVote.objects.get(voter_id=profile_id, comment_id=comment_id).score
    except CommentVote.DoesNotExist:
        return 0


def _get_visible_reply_count_batch(args_list):
    """Batch fetch visible reply counts for comments."""
    comment_ids = [args[0] for args in args_list]

    # Count visible replies for each comment
    from django.db.models import Count, Q

    counts = dict(
        Comment.objects.filter(id__in=comment_ids)
        .annotate(
            reply_count=Count("replies", distinct=True, filter=Q(replies__hidden=False))
        )
        .values_list("id", "reply_count")
    )

    return [counts.get(cid, 0) for cid in comment_ids]


@cache_wrapper(prefix="gvrc", batch_fn=_get_visible_reply_count_batch)
def get_visible_reply_count(comment_id):
    """Get count of visible replies for a comment."""
    return Comment.objects.filter(parent_id=comment_id, hidden=False).count()


@cache_wrapper(prefix="ctlcids2")
def get_top_level_comment_ids(content_type_id, object_id, sort_by, sort_order):
    """
    Get cached list of top-level comment IDs for an object.

    Args:
        content_type_id: ContentType ID
        object_id: Object ID
        sort_by: 'time' or 'score'
        sort_order: 'asc' or 'desc'

    Returns:
        List of comment IDs in the requested order
    """
    queryset = Comment.objects.filter(
        content_type_id=content_type_id,
        object_id=object_id,
        parent=None,
        hidden=False,
    )

    if sort_by == "score":
        if sort_order == "desc":
            queryset = queryset.order_by("-score", "-time")
        else:
            queryset = queryset.order_by("score", "-time")
    else:  # time
        if sort_order == "desc":
            queryset = queryset.order_by("-time")
        else:
            queryset = queryset.order_by("time")

    return list(queryset.values_list("id", flat=True))


@cache_wrapper(prefix="crids")
def get_reply_ids(parent_comment_id, sort_order):
    """
    Get cached list of reply comment IDs for a parent comment.

    Args:
        parent_comment_id: Parent comment ID
        sort_order: 'asc' or 'desc'

    Returns:
        List of reply comment IDs in the requested order
    """
    queryset = Comment.objects.filter(
        parent_id=parent_comment_id,
        hidden=False,
    )

    if sort_order == "desc":
        queryset = queryset.order_by("-time")
    else:
        queryset = queryset.order_by("time")

    return list(queryset.values_list("id", flat=True))


# Batch function for Comment caching
def _get_comment_batch(args_list):
    """
    Batch fetch comment data for caching.

    Args:
        args_list: List of (comment_id,) tuples

    Returns:
        List of dictionaries with comment data, or None for deleted comments
    """
    comment_ids = [args[0] for args in args_list]

    # Use .values() instead of .only() to avoid triggering MPTT's __init__
    comments = Comment.objects.filter(id__in=comment_ids).values(
        "id",
        "body",
        "score",
        "time",
        "author_id",
        "hidden",
        "content_type_id",
        "object_id",
        "parent_id",
        "revision_count",
    )

    comment_dict = {}
    for comment in comments:
        comment_dict[comment["id"]] = {
            "body": comment["body"],
            "score": comment["score"],
            "time": comment["time"].isoformat() if comment["time"] else None,
            "author_id": comment["author_id"],
            "hidden": comment["hidden"],
            "content_type_id": comment["content_type_id"],
            "object_id": comment["object_id"],
            "parent_id": comment["parent_id"],
            "revision_count": comment["revision_count"],
        }

    results = []
    for comment_id in comment_ids:
        if comment_id in comment_dict:
            results.append(comment_dict[comment_id])
        else:
            # Comment was deleted, return None
            results.append(None)

    return results


@cache_wrapper(prefix="cmt2", batch_fn=_get_comment_batch)
def _get_comment(comment_id):
    """Get cached comment data dictionary."""
    results = _get_comment_batch([(comment_id,)])
    return results[0]


def get_content_author_ids(content_type_id, object_id):
    """
    Get author IDs for a content object (BlogPost, Problem, etc.).
    Returns a set of profile IDs who are authors.

    Zero DB calls when get_author_ids cache is warm:
    - ContentType.objects.get() is cached by Django
    - get_author_ids() is cached via cache_wrapper
    - We create a bare instance (id only) to avoid a DB fetch

    All commentable models (Problem, BlogPost, Contest, Solution)
    must have get_author_ids(). This is enforced by assertion.
    """
    from django.contrib.contenttypes.models import ContentType

    try:
        content_type = ContentType.objects.get(id=content_type_id)
        model_class = content_type.model_class()
        assert hasattr(
            model_class, "get_author_ids"
        ), f"{model_class.__name__} must implement get_author_ids()"

        # Create bare instance with just id — avoids DB query.
        # cache_wrapper uses arg.id for cache keys, so this
        # hits the same cache as a real instance.
        obj = model_class(id=object_id)
        return set(obj.get_author_ids())
    except ContentType.DoesNotExist:
        return set()
