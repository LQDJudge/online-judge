from datetime import timezone as datetime_timezone

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models, transaction
from django.db.models import CASCADE, Q, Count, Exists, Max, Min, OuterRef
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy as _
from django.contrib.contenttypes.fields import GenericRelation

from lupa import LuaRuntime
from moss import (
    MOSS_LANG_C,
    MOSS_LANG_CC,
    MOSS_LANG_JAVA,
    MOSS_LANG_PYTHON,
    MOSS_LANG_PASCAL,
)
from datetime import timedelta, datetime

from judge import contest_format
from judge.models.problem import Problem
from judge.models.profile import Organization, Profile
from judge.models.submission import Submission
from judge.ratings import rate_contest
from judge.models.pagevote import PageVotable
from judge.models.bookmark import Bookmarkable
from judge.fulltext import SearchManager
from judge.caching import cache_wrapper
from judge.utils.identity import ImmutableIdentityMixin
from judge.utils.content_lock import apply_publication_lock

__all__ = [
    "Contest",
    "ContestTag",
    "ContestParticipation",
    "ContestProblem",
    "ContestSubmission",
    "Rating",
    "ContestProblemClarification",
    "ContestsSummary",
    "OfficialContest",
    "OfficialContestCategory",
    "OfficialContestLocation",
    "get_contest_problem_ids",
    "get_latest_contest_clarification_id",
    "get_recent_contest_clarification_data",
    "get_global_rating_range",
]


MAX_CONTEST_WINDOW = timedelta(days=7)
CONTEST_CLARIFICATION_POLL_MINUTES = 1
CONTEST_CLARIFICATION_CACHE_SECONDS = 55


class ContestTag(models.Model):
    color_validator = RegexValidator("^#(?:[A-Fa-f0-9]{3}){1,2}$", _("Invalid colour."))

    name = models.CharField(
        max_length=20,
        verbose_name=_("tag name"),
        unique=True,
        validators=[
            RegexValidator(
                r"^[a-z-]+$", message=_("Lowercase letters and hyphens only.")
            )
        ],
    )
    color = models.CharField(
        max_length=7, verbose_name=_("tag colour"), validators=[color_validator]
    )
    description = models.TextField(verbose_name=_("tag description"), blank=True)

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("contest_tag", args=[self.name])

    @property
    def text_color(self, cache={}):
        if self.color not in cache:
            if len(self.color) == 4:
                r, g, b = [ord(bytes.fromhex(i * 2)) for i in self.color[1:]]
            else:
                r, g, b = [i for i in bytes.fromhex(self.color[1:])]
            cache[self.color] = (
                "#000" if 299 * r + 587 * g + 144 * b > 140000 else "#fff"
            )
        return cache[self.color]

    class Meta:
        verbose_name = _("contest tag")
        verbose_name_plural = _("contest tags")


class Contest(models.Model, PageVotable, Bookmarkable):
    SCOREBOARD_VISIBLE = "V"
    SCOREBOARD_AFTER_CONTEST = "C"
    SCOREBOARD_AFTER_PARTICIPATION = "P"
    SCOREBOARD_VISIBILITY = (
        (SCOREBOARD_VISIBLE, _("Visible")),
        (SCOREBOARD_AFTER_CONTEST, _("Hidden for duration of contest")),
        (SCOREBOARD_AFTER_PARTICIPATION, _("Hidden for duration of participation")),
    )
    key = models.CharField(
        max_length=30,
        verbose_name=_("contest id"),
        unique=True,
        validators=[RegexValidator("^[a-z0-9]+$", _("Contest id must be ^[a-z0-9]+$"))],
    )
    name = models.CharField(
        max_length=150, verbose_name=_("contest name"), db_index=True
    )
    authors = models.ManyToManyField(
        Profile,
        verbose_name=_("authors"),
        help_text=_("These users will be able to edit the contest."),
        related_name="authors+",
    )
    curators = models.ManyToManyField(
        Profile,
        verbose_name=_("curators"),
        help_text=_(
            "These users will be able to edit the contest, "
            "but will not be listed as authors."
        ),
        related_name="curators+",
        blank=True,
    )
    testers = models.ManyToManyField(
        Profile,
        verbose_name=_("testers"),
        help_text=_(
            "These users will be able to view the contest, " "but not edit it."
        ),
        blank=True,
        related_name="testers+",
    )
    description = models.TextField(verbose_name=_("description"), blank=True)
    problems = models.ManyToManyField(
        Problem, verbose_name=_("problems"), through="ContestProblem"
    )
    start_time = models.DateTimeField(verbose_name=_("start time"), db_index=True)
    end_time = models.DateTimeField(verbose_name=_("end time"), db_index=True)
    time_limit = models.DurationField(
        verbose_name=_("time limit"),
        blank=True,
        null=True,
        help_text=_(
            "Format hh:mm:ss. For example, if you want a 2-hour contest, enter 02:00:00"
        ),
    )
    end_attempt_on_leave = models.BooleanField(
        verbose_name=_("End attempt on leave"),
        default=False,
        help_text=_(
            "Participants must end their official attempt before leaving or switching contests. "
            "They can then spectate, but cannot resume the attempt."
        ),
    )
    freeze_after = models.DurationField(
        verbose_name=_("freeze after"),
        blank=True,
        null=True,
        help_text=_(
            "Format hh:mm:ss. For example, if you want to freeze contest after 2 hours, enter 02:00:00"
        ),
    )
    is_visible = models.BooleanField(
        verbose_name=_("publicly visible"),
        default=False,
        help_text=_(
            "Should be set even for organization-private contests, where it "
            "determines whether the contest is visible to members of the "
            "specified organizations."
        ),
    )
    is_locked = models.BooleanField(default=False, verbose_name=_("content locked"))
    is_rated = models.BooleanField(
        verbose_name=_("contest rated"),
        help_text=_("Whether this contest can be rated."),
        default=False,
    )
    scoreboard_visibility = models.CharField(
        verbose_name=_("scoreboard visibility"),
        default=SCOREBOARD_VISIBLE,
        max_length=1,
        help_text=_("Scoreboard visibility through the duration " "of the contest"),
        choices=SCOREBOARD_VISIBILITY,
    )
    view_contest_scoreboard = models.ManyToManyField(
        Profile,
        verbose_name=_("view contest scoreboard"),
        blank=True,
        related_name="view_contest_scoreboard",
        help_text=_("These users will be able to view the scoreboard."),
    )
    public_scoreboard = models.BooleanField(
        verbose_name=_("public scoreboard"),
        help_text=_("Ranking page is public even for private contests."),
        default=False,
    )
    use_clarifications = models.BooleanField(
        verbose_name=_("no comments"),
        help_text=_("Use clarification system instead of comments."),
        default=True,
    )
    rating_floor = models.IntegerField(
        verbose_name=("rating floor"),
        help_text=_("Rating floor for contest"),
        null=True,
        blank=True,
    )
    rating_ceiling = models.IntegerField(
        verbose_name=("rating ceiling"),
        help_text=_("Rating ceiling for contest"),
        null=True,
        blank=True,
    )
    rate_all = models.BooleanField(
        verbose_name=_("rate all"),
        help_text=_("Rate all users who joined."),
        default=False,
    )
    rate_exclude = models.ManyToManyField(
        Profile,
        verbose_name=_("exclude from ratings"),
        blank=True,
        related_name="rate_exclude+",
    )
    is_private = models.BooleanField(
        verbose_name=_("private to specific users"), default=False
    )
    private_contestants = models.ManyToManyField(
        Profile,
        blank=True,
        verbose_name=_("private contestants"),
        help_text=_("If private, only these users may see the contest"),
        related_name="private_contestants+",
    )
    hide_problem_tags = models.BooleanField(
        verbose_name=_("hide problem tags"),
        help_text=_("Whether problem tags should be hidden by default."),
        default=True,
    )
    run_pretests_only = models.BooleanField(
        verbose_name=_("run pretests only"),
        help_text=_(
            "Whether judges should grade pretests only, versus all "
            "testcases. Commonly set during a contest, then unset "
            "prior to rejudging user submissions when the contest ends."
        ),
        default=False,
    )
    is_organization_private = models.BooleanField(
        verbose_name=_("private to organizations"), default=False
    )
    organizations = models.ManyToManyField(
        Organization,
        blank=True,
        verbose_name=_("organizations"),
        help_text=_("If private, only these organizations may see the contest"),
    )
    is_in_course = models.BooleanField(
        verbose_name=_("contest in course"),
        default=False,
    )
    og_image = models.CharField(
        verbose_name=_("OpenGraph image"), default="", max_length=150, blank=True
    )
    logo_override_image = models.CharField(
        verbose_name=_("Logo override image"),
        default="",
        max_length=150,
        blank=True,
        help_text=_(
            "This image will replace the default site logo for users "
            "inside the contest."
        ),
    )
    tags = models.ManyToManyField(
        ContestTag, verbose_name=_("contest tags"), blank=True, related_name="contests"
    )
    user_count = models.IntegerField(
        verbose_name=_("the amount of live participants"), default=0
    )
    summary = models.TextField(
        blank=True,
        verbose_name=_("contest summary"),
        help_text=_(
            "Plain-text, shown in meta description tag, e.g. for social media."
        ),
    )
    access_code = models.CharField(
        verbose_name=_("access code"),
        blank=True,
        default="",
        max_length=255,
        help_text=_(
            "An optional code to prompt contestants before they are allowed "
            "to join the contest. Leave it blank to disable."
        ),
    )
    banned_users = models.ManyToManyField(
        Profile,
        verbose_name=_("Banned users"),
        blank=True,
        help_text=_("Bans the selected users from joining this contest."),
    )
    format_name = models.CharField(
        verbose_name=_("contest format"),
        default="default",
        max_length=32,
        choices=contest_format.choices(),
        help_text=_("The contest format module to use."),
    )
    format_config = models.JSONField(
        verbose_name=_("contest format configuration"),
        null=True,
        blank=True,
        help_text=_(
            "A JSON object to serve as the configuration for the chosen contest format "
            "module. Leave empty to use None. Exact format depends on the contest format "
            "selected."
        ),
    )
    problem_label_script = models.TextField(
        verbose_name="contest problem label script",
        blank=True,
        help_text="A custom Lua function to generate problem labels. Requires a "
        "single function with an integer parameter, the zero-indexed "
        "contest problem index, and returns a string, the label.",
    )
    points_precision = models.IntegerField(
        verbose_name=_("precision points"),
        default=2,
        validators=[MinValueValidator(0), MaxValueValidator(10)],
        help_text=_("Number of digits to round points to."),
    )
    rate_limit = models.PositiveIntegerField(
        verbose_name=(_("rate limit")),
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        help_text=_(
            "Maximum number of submissions per minute. Leave empty if you don't want rate limit."
        ),
    )
    comments = GenericRelation("Comment")
    comment_locks = GenericRelation("CommentLock")
    pagevote = GenericRelation("PageVote")
    bookmark = GenericRelation("BookMark")
    objects = SearchManager(("key", "name"))

    @cached_property
    def format_class(self):
        return contest_format.formats[self.format_name]

    @cached_property
    def format(self):
        return self.format_class(self, self.format_config)

    @cached_property
    def get_label_for_problem(self):
        def DENY_ALL(obj, attr_name, is_setting):
            raise AttributeError()

        lua = LuaRuntime(
            attribute_filter=DENY_ALL, register_eval=False, register_builtins=False
        )
        return lua.eval(
            self.problem_label_script or self.format.get_contest_problem_label_script()
        )

    def clean(self):
        # Django will complain if you didn't fill in start_time or end_time, so we don't have to.
        if self.start_time and self.end_time and self.start_time >= self.end_time:
            raise ValidationError(_("End time must be after start time"))
        if self.start_time and self.end_time:
            contest_duration = self.end_time - self.start_time
            max_duration = min(contest_duration, MAX_CONTEST_WINDOW)

            if self.time_limit is not None:
                if self.time_limit <= timedelta(0):
                    raise ValidationError(
                        {"time_limit": _("Time limit must be positive.")}
                    )
                if self.time_limit > max_duration:
                    raise ValidationError(
                        {
                            "time_limit": _("Time limit cannot exceed %(max)s.")
                            % {"max": max_duration}
                        }
                    )

            if self.freeze_after is not None:
                if self.freeze_after < timedelta(0):
                    raise ValidationError(
                        {"freeze_after": _("Freeze time cannot be negative.")}
                    )
                if self.freeze_after > max_duration:
                    raise ValidationError(
                        {
                            "freeze_after": _("Freeze time cannot exceed %(max)s.")
                            % {"max": max_duration}
                        }
                    )
        self.format_class.validate(self.format_config)

        try:
            # a contest should have at least one problem, with contest problem index 0
            # so test it to see if the script returns a valid label.
            label = self.get_label_for_problem(0)
        except Exception as e:
            raise ValidationError("Contest problem label script: %s" % e)
        else:
            if not isinstance(label, str):
                raise ValidationError(
                    "Contest problem label script: script should return a string."
                )

    def save(self, *args, **kwargs):
        earliest_start_time = datetime(1999, 5, 4).replace(tzinfo=datetime_timezone.utc)
        apply_publication_lock(self, "is_visible", kwargs)
        if self.start_time < earliest_start_time:
            self.start_time = earliest_start_time

        # If start_time is more than a year from now, set it to a year from now
        now = timezone.now()
        one_year_from_now = now + timedelta(days=365)
        if self.start_time > one_year_from_now:
            self.start_time = one_year_from_now

        if self.end_time < self.start_time:
            self.end_time = self.start_time + timedelta(hours=1)

        one_year_later = self.start_time + timedelta(days=365)
        if self.end_time > one_year_later:
            self.end_time = one_year_later

        if self.time_limit and self.time_limit > MAX_CONTEST_WINDOW:
            self.time_limit = MAX_CONTEST_WINDOW

        if self.freeze_after and self.freeze_after > MAX_CONTEST_WINDOW:
            self.freeze_after = MAX_CONTEST_WINDOW

        super().save(*args, **kwargs)

        if not hasattr(self, "_updating_stats_only"):
            cache.delete_many(["generated-meta-contest:%d" % self.id])

    def is_in_contest(self, user):
        if user.is_authenticated:
            profile = user.profile
            return (
                profile
                and profile.current_contest is not None
                and profile.current_contest.contest == self
            )
        return False

    def can_see_own_scoreboard(self, user):
        if self.can_see_full_scoreboard(user):
            return True
        if not self.can_join:
            return False
        if not self.show_scoreboard and not self.is_in_contest(user):
            return False
        return True

    def can_see_problems(self, user):
        if user.is_authenticated:
            if user.has_perm("judge.see_private_contest") or user.has_perm(
                "judge.edit_all_contest"
            ):
                return True
            if user.profile.id in self.editor_ids:
                return True
            if user.profile.id in self.tester_ids:
                return True
        return self.can_join

    def can_view_problemset(self, user, participation=None):
        if user.is_superuser:
            return True
        if user.is_authenticated:
            profile_id = user.profile.id
            if profile_id in self.editor_ids or profile_id in self.tester_ids:
                return True
        return self.can_join and (
            self.ended
            or (participation is not None and participation.contest_id == self.pk)
        )

    def can_see_full_scoreboard(self, user):
        if self.show_scoreboard:
            return True
        if not user.is_authenticated:
            return False
        if user.has_perm("judge.see_private_contest") or user.has_perm(
            "judge.edit_all_contest"
        ):
            return True
        if user.profile.id in self.editor_ids:
            return True
        if self.view_contest_scoreboard.filter(id=user.profile.id).exists():
            return True
        if (
            self.scoreboard_visibility == self.SCOREBOARD_AFTER_PARTICIPATION
            and self.has_completed_contest(user)
        ):
            return True
        return False

    def has_completed_contest(self, user):
        if user.is_authenticated:
            participation = self.users.filter(
                virtual=ContestParticipation.LIVE, user=user.profile
            ).first()
            if participation and participation.ended:
                return True
        return False

    @cached_property
    def show_scoreboard(self):
        if not self.can_join:
            return False
        if (
            self.scoreboard_visibility
            in (self.SCOREBOARD_AFTER_CONTEST, self.SCOREBOARD_AFTER_PARTICIPATION)
            and not self.ended
        ):
            return False
        return True

    @property
    def contest_window_length(self):
        return self.end_time - self.start_time

    @property
    def virtual_duration(self):
        return self.time_limit or self.contest_window_length

    @cached_property
    def _now(self):
        # This ensures that all methods talk about the same now.
        return timezone.now()

    @cached_property
    def can_join(self):
        return self.start_time <= self._now

    @property
    def time_before_start(self):
        if self.start_time >= self._now:
            return self.start_time - self._now
        else:
            return None

    @property
    def time_before_end(self):
        if self.end_time >= self._now:
            return self.end_time - self._now
        else:
            return None

    @cached_property
    def ended(self):
        return self.end_time < self._now

    @cache_wrapper(prefix="Coai")
    def _author_ids(self):
        return set(
            Contest.authors.through.objects.filter(contest=self).values_list(
                "profile_id", flat=True
            )
        )

    def get_author_ids(self):
        return list(self._author_ids())

    @cache_wrapper(prefix="Coci")
    def _curator_ids(self):
        return set(
            Contest.curators.through.objects.filter(contest=self).values_list(
                "profile_id", flat=True
            )
        )

    @cache_wrapper(prefix="Coti")
    def _tester_ids(self):
        return set(
            Contest.testers.through.objects.filter(contest=self).values_list(
                "profile_id", flat=True
            )
        )

    @cached_property
    def author_ids(self):
        return self._author_ids()

    @cached_property
    def editor_ids(self):
        return self.author_ids.union(self._curator_ids())

    @cached_property
    def tester_ids(self):
        return self._tester_ids()

    def get_organization_ids(self):
        return _get_contest_organization_ids(self.id)

    @classmethod
    def prefetch_organization_ids(cls, *contest_ids):
        """Prefetch organization IDs for multiple contests"""
        _get_contest_organization_ids.batch([(id,) for id in contest_ids])

    def get_organizations(self):
        organization_ids = self.get_organization_ids()
        return Organization.get_cached_instances(*organization_ids)

    def get_visible_organizations(self, user):
        return Organization.visible_instances(self.get_organization_ids(), user)

    def __str__(self):
        return f"{self.name} ({self.key})"

    def get_absolute_url(self):
        return reverse("contest_view", args=(self.key,))

    def update_user_count(self):
        self.user_count = self.users.filter(virtual=0).count()
        self.save(update_fields=["user_count"])

    update_user_count.alters_data = True

    class Inaccessible(Exception):
        pass

    class PrivateContest(Exception):
        pass

    def access_check(self, user):
        # Do unauthenticated check here so we can skip authentication checks later on.
        if not user.is_authenticated:
            # Unauthenticated users can only see visible, non-private contests
            if not self.is_visible:
                raise self.Inaccessible()
            if self.is_private or self.is_organization_private:
                raise self.PrivateContest()
            return

        # If the user can view or edit all contests
        if user.has_perm("judge.see_private_contest") or user.has_perm(
            "judge.edit_all_contest"
        ):
            return

        # User is organizer or curator for contest
        if user.profile.id in self.editor_ids:
            return

        # User is tester for contest
        if user.profile.id in self.tester_ids:
            return

        # Contest is not publicly visible
        if not self.is_visible:
            raise self.Inaccessible()

        if self.is_in_course:
            from judge.models import Course, CourseContest

            course_contest = CourseContest.objects.filter(contest=self).first()
            if Course.is_accessible_by(course_contest.course, user.profile):
                return
            raise self.Inaccessible()

        # Contest is not private
        if not self.is_private and not self.is_organization_private:
            return

        if self.view_contest_scoreboard.filter(id=user.profile.id).exists():
            return

        in_org = self.organizations.filter(
            id__in=user.profile.get_content_organizations()
        ).exists()
        in_users = self.private_contestants.filter(id=user.profile.id).exists()

        if not self.is_private and self.is_organization_private:
            if in_org:
                return
            raise self.PrivateContest()

        if self.is_private and not self.is_organization_private:
            if in_users:
                return
            raise self.PrivateContest()

        if self.is_private and self.is_organization_private:
            if in_org and in_users:
                return
            raise self.PrivateContest()

    def is_accessible_by(self, user):
        try:
            self.access_check(user)
        except (self.Inaccessible, self.PrivateContest):
            return False
        else:
            return True

    def can_manage_activity_by(self, user):
        if not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        # If the user can edit all contests
        if user.has_perm("judge.edit_all_contest"):
            return True

        # If the user is a contest organizer or curator
        if hasattr(user, "profile") and user.profile.id in self.editor_ids:
            return True

        return False

    def disqualifications_locked_for(self, user):
        # Published contests can already be locked while live moderation is needed.
        return self.is_locked and self.ended and not user.is_superuser

    def can_manage_disqualifications_by(self, user):
        if self.disqualifications_locked_for(user):
            return False
        return self.can_manage_activity_by(user)

    def is_editable_by(self, user):
        return (
            user.is_superuser or not self.is_locked
        ) and self.can_manage_activity_by(user)

    def can_request_public_by(self, user):
        """Who may request this contest be made public site-wide.

        Mirrors the problem flow's qualification model: requesting site-wide
        public is a vetted-setter action, so the requester must hold the same
        qualification needed to author/publish problems (``judge.add_problem``)
        AND be able to edit this contest. Superusers always qualify.

        Used by the Request public / Re-run / Cancel controls on the contest
        edit page and their endpoints, so the button is shown to exactly the
        users who can actually use it.
        """
        if not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return (
            user.has_perm("judge.edit_all_contest")
            or (hasattr(user, "profile") and user.profile.pk in self.editor_ids)
        ) and user.has_perm("judge.add_problem")

    @classmethod
    def get_visible_contests(cls, user, show_own_contests_only=False):
        if not user.is_authenticated:
            return cls.objects.filter(
                is_visible=True,
                is_organization_private=False,
                is_private=False,
                is_in_course=False,
            ).defer("description")

        queryset = cls.objects.defer("description")
        if (
            user.has_perm("judge.see_private_contest")
            or user.has_perm("judge.edit_all_contest")
        ) and not show_own_contests_only:
            return queryset

        profile = user.profile
        scoreboard_access = Exists(
            cls.view_contest_scoreboard.through.objects.filter(
                contest_id=OuterRef("pk"), profile_id=profile.id
            )
        )
        private_access = Exists(
            cls.private_contestants.through.objects.filter(
                contest_id=OuterRef("pk"), profile_id=profile.id
            )
        )
        organization_access = Exists(
            cls.organizations.through.objects.filter(
                contest_id=OuterRef("pk"),
                organization_id__in=profile.get_content_organizations().values("id"),
            )
        )
        course_access = Exists(
            cls.objects.filter(
                pk=OuterRef("pk"),
                course__course__courserole__user_id=profile.id,
            )
        )
        author_access = Exists(
            cls.authors.through.objects.filter(
                contest_id=OuterRef("pk"), profile_id=profile.id
            )
        )
        curator_access = Exists(
            cls.curators.through.objects.filter(
                contest_id=OuterRef("pk"), profile_id=profile.id
            )
        )
        tester_access = Exists(
            cls.testers.through.objects.filter(
                contest_id=OuterRef("pk"), profile_id=profile.id
            )
        )

        visible_scope = (
            scoreboard_access
            | Q(
                is_organization_private=False,
                is_private=False,
                is_in_course=False,
            )
            | (Q(is_organization_private=False, is_private=True) & private_access)
            | (Q(is_organization_private=True, is_private=False) & organization_access)
            | (
                Q(is_organization_private=True, is_private=True)
                & organization_access
                & private_access
            )
            | (Q(is_in_course=True) & course_access)
        )
        visibility = Q(is_visible=True) & visible_scope
        visibility |= author_access | curator_access | tester_access
        return queryset.filter(visibility)

    def rate(self):
        Rating.objects.filter(
            contest__end_time__range=(self.end_time, self._now)
        ).delete()
        rated = list(
            Contest.objects.filter(
                is_rated=True,
                end_time__range=(self.end_time, self._now),
            ).order_by("end_time")
        )
        for contest in rated:
            rate_contest(contest)
        return rated

    class Meta:
        permissions = (
            ("see_private_contest", _("See private contests")),
            ("edit_own_contest", _("Edit own contests")),
            ("edit_all_contest", _("Edit all contests")),
            ("clone_contest", _("Clone contest")),
            ("moss_contest", _("MOSS contest")),
            ("contest_rating", _("Rate contests")),
            ("contest_access_code", _("Contest access codes")),
            ("create_private_contest", _("Create private contests")),
            ("change_contest_visibility", _("Change contest visibility")),
            ("contest_problem_label", _("Edit contest problem label script")),
        )
        verbose_name = _("contest")
        verbose_name_plural = _("contests")


class ContestParticipation(models.Model):
    LIVE = 0
    SPECTATE = -1

    contest = models.ForeignKey(
        Contest,
        verbose_name=_("associated contest"),
        related_name="users",
        on_delete=CASCADE,
    )
    user = models.ForeignKey(
        Profile,
        verbose_name=_("user"),
        related_name="contest_history",
        on_delete=CASCADE,
    )
    real_start = models.DateTimeField(
        verbose_name=_("start time"), default=timezone.now, db_column="start"
    )
    ended_early_at = models.DateTimeField(null=True, blank=True, editable=False)
    score = models.FloatField(verbose_name=_("score"), default=0)
    cumtime = models.BigIntegerField(verbose_name=_("cumulative time"), default=0)
    is_disqualified = models.BooleanField(
        verbose_name=_("is disqualified"),
        default=False,
        help_text=_("Whether this participation is disqualified."),
    )
    tiebreaker = models.FloatField(verbose_name=_("tie-breaking field"), default=0.0)
    virtual = models.IntegerField(
        verbose_name=_("virtual participation id"),
        default=LIVE,
        help_text=_("0 means non-virtual, otherwise the n-th virtual participation."),
    )
    format_data = models.JSONField(
        verbose_name=_("contest format specific data"), null=True, blank=True
    )
    format_data_final = models.JSONField(
        verbose_name=_("same as format_data, but including frozen results"),
        null=True,
        blank=True,
    )
    score_final = models.FloatField(verbose_name=_("final score"), default=0)
    cumtime_final = models.BigIntegerField(
        verbose_name=_("final cumulative time"), default=0
    )

    def save_results(self):
        # A judge can finish processing a submission after the participant
        # leaves. Never overwrite their finish time with a stale model value.
        self.save(
            update_fields=[
                "score",
                "cumtime",
                "tiebreaker",
                "format_data",
                "score_final",
                "cumtime_final",
                "format_data_final",
            ]
        )

    save_results.alters_data = True

    def recompute_results(self):
        with transaction.atomic():
            # A judge may have loaded this attempt before a disqualification
            # or reinstatement. Serialize rescoring with that decision.
            self.refresh_from_db(
                fields=["is_disqualified"],
                from_queryset=ContestParticipation.objects.select_for_update(),
            )
            self.contest.format.update_participation(self)
            if self.is_disqualified:
                self.score = -9999
                self.score_final = -9999
                self.save(update_fields=["score", "score_final"])

    recompute_results.alters_data = True

    @transaction.atomic
    def set_disqualified(self, disqualified):
        self.is_disqualified = disqualified
        self.save(update_fields=["is_disqualified"])
        self.recompute_results()
        if self.contest.is_rated and self.contest.ratings.exists():
            self.contest.rate()
        if self.is_disqualified:
            if self.user.current_contest == self:
                self.user.remove_contest()
            self.contest.banned_users.add(self.user)
        else:
            self.contest.banned_users.remove(self.user)

    set_disqualified.alters_data = True

    @property
    def live(self):
        return self.virtual == self.LIVE

    @property
    def spectate(self):
        return self.virtual == self.SPECTATE

    @cached_property
    def start(self):
        contest = self.contest
        return (
            contest.start_time
            if contest.time_limit is None and (self.live or self.spectate)
            else self.real_start
        )

    @cached_property
    def end_time(self):
        contest = self.contest
        if self.spectate:
            return contest.end_time
        if self.virtual:
            return self.real_start + contest.virtual_duration
        deadline = contest.end_time
        if contest.time_limit is not None:
            deadline = min(deadline, self.real_start + contest.time_limit)
        if self.ended_early_at is not None:
            deadline = min(deadline, self.ended_early_at)
        return deadline

    @property
    def requires_explicit_finish(self):
        return self.live and self.contest.end_attempt_on_leave and not self.ended

    @cached_property
    def _now(self):
        # This ensures that all methods talk about the same now.
        return timezone.now()

    @property
    def ended(self):
        if self.live and self.ended_early_at is not None:
            return True
        return self.end_time is not None and self.end_time < self._now

    @property
    def time_remaining(self):
        end = self.end_time
        if not self.ended and end is not None and end >= self._now:
            return end - self._now

    def __str__(self):
        if self.spectate:
            return gettext("%(username)s spectating in %(contest)s") % {
                "username": self.user.username,
                "contest": self.contest.name,
            }
        if self.virtual:
            return gettext("%(username)s in %(contest)s, v%(virtual)d") % {
                "username": self.user.username,
                "contest": self.contest.name,
                "virtual": self.virtual,
            }
        return gettext("%(username)s in %(contest)s") % {
            "username": self.user.username,
            "contest": self.contest.name,
        }

    class Meta:
        verbose_name = _("contest participation")
        verbose_name_plural = _("contest participations")

        unique_together = ("contest", "user", "virtual")


class ContestProblem(ImmutableIdentityMixin, models.Model):
    immutable_identity_fields = ("problem_id", "quiz_id", "contest_id")

    # Made nullable to support quiz integration
    problem = models.ForeignKey(
        Problem,
        verbose_name=_("problem"),
        related_name="contests",
        on_delete=CASCADE,
        null=True,
        blank=True,
    )
    # New field for quiz support
    quiz = models.ForeignKey(
        "Quiz",  # String reference to avoid circular import
        verbose_name=_("quiz"),
        related_name="contest_quizzes",
        on_delete=CASCADE,
        null=True,
        blank=True,
    )
    contest = models.ForeignKey(
        Contest,
        verbose_name=_("contest"),
        related_name="contest_problems",
        on_delete=CASCADE,
    )
    points = models.IntegerField(verbose_name=_("points"))
    initial_ac_score = models.FloatField(
        verbose_name=_("initial AC score"),
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text=_(
            "Score for an AC at contest start. Leave blank to use "
            "round(10 / 3 * points)."
        ),
    )
    partial = models.BooleanField(default=True, verbose_name=_("partial"))
    is_pretested = models.BooleanField(default=False, verbose_name=_("is pretested"))
    order = models.PositiveIntegerField(verbose_name=_("order"))
    show_testcases = models.BooleanField(
        verbose_name=_("visible testcases"),
        default=False,
    )
    max_submissions = models.IntegerField(
        help_text=_(
            "Maximum number of submissions for this problem, " "or 0 for no limit."
        ),
        verbose_name=_("max submissions"),
        default=0,
        validators=[
            MinValueValidator(0, _("Why include a problem you " "can't submit to?"))
        ],
    )
    hidden_subtasks = models.CharField(
        help_text=_("Separated by commas, e.g: 2, 3"),
        verbose_name=_("hidden subtasks"),
        null=True,
        blank=True,
        max_length=20,
    )
    is_result_hidden = models.BooleanField(
        default=False,
        verbose_name=_("hide results"),
        help_text=_(
            "Hide all results for this problem/quiz from non-editors. "
            "Shows ? instead of scores."
        ),
    )

    def clean(self):
        # Ensure exactly one of problem or quiz is set
        if not self.problem and not self.quiz:
            raise ValidationError(_("Either problem or quiz must be set"))
        if self.problem and self.quiz:
            raise ValidationError(_("Cannot set both problem and quiz"))
        if (
            self.initial_ac_score is not None
            and self.points is not None
            and self.initial_ac_score < self.points
        ):
            raise ValidationError(_("Initial AC score cannot be less than points."))

    def save(self, *args, **kwargs):
        recompute_participations = kwargs.pop("recompute_participations", True)
        self.validate_immutable_identity()
        self.full_clean()  # Validate before saving
        # Check if is_result_hidden changed
        is_result_hidden_changed = False
        update_fields = kwargs.get("update_fields")
        saves_result_hidden = (
            update_fields is None or "is_result_hidden" in update_fields
        )
        if self.pk and saves_result_hidden:
            try:
                old = ContestProblem.objects.get(pk=self.pk)
                if old.is_result_hidden != self.is_result_hidden:
                    is_result_hidden_changed = True
            except ContestProblem.DoesNotExist:
                pass
        super().save(*args, **kwargs)
        # Invalidate the cache when a contest problem is updated
        get_contest_problem_points.dirty(self.contest_id)
        get_contest_problem_ids.dirty(self.contest_id)
        # Recompute all participations when is_result_hidden changes
        if is_result_hidden_changed:
            ContestSubmission.objects.filter(problem=self).exclude(
                is_result_hidden=self.is_result_hidden
            ).update(is_result_hidden=self.is_result_hidden)
            if recompute_participations:
                for participation in self.contest.users.filter(virtual__gte=0):
                    participation.recompute_results()

    save.alters_data = True

    def delete(self, *args, **kwargs):
        contest_id = self.contest_id
        super().delete(*args, **kwargs)
        # Invalidate the cache when a contest problem is deleted
        get_contest_problem_points.dirty(contest_id)
        get_contest_problem_ids.dirty(contest_id)

    delete.alters_data = True

    @property
    def clarifications(self):
        return ContestProblemClarification.objects.filter(
            Q(problem=self) | Q(contest=self.contest, problem__isnull=True)
        ).select_related("contest", "problem__problem")

    @property
    def display_name(self):
        """Get display name for either problem or quiz"""
        if self.problem:
            return self.problem.name
        elif self.quiz:
            return self.quiz.title
        return ""

    @property
    def is_quiz(self):
        """Check if this is a quiz rather than a problem"""
        return self.quiz is not None

    def __str__(self):
        if self.problem:
            return f"{self.contest.name} - {self.problem.name}"
        elif self.quiz:
            return f"{self.contest.name} - {self.quiz.title}"
        return f"{self.contest.name} - Unknown"

    class Meta:
        # Updated to handle both problem and quiz uniqueness
        unique_together = [
            ("problem", "contest"),
            ("quiz", "contest"),
        ]
        verbose_name = _("contest problem")
        verbose_name_plural = _("contest problems")


class ContestSubmission(models.Model):
    submission = models.OneToOneField(
        Submission,
        verbose_name=_("submission"),
        related_name="contest",
        on_delete=CASCADE,
    )
    problem = models.ForeignKey(
        ContestProblem,
        verbose_name=_("problem"),
        on_delete=CASCADE,
        related_name="submissions",
        related_query_name="submission",
    )
    participation = models.ForeignKey(
        ContestParticipation,
        verbose_name=_("participation"),
        on_delete=CASCADE,
        related_name="submissions",
        related_query_name="submission",
    )
    points = models.FloatField(default=0.0, verbose_name=_("points"))
    is_pretest = models.BooleanField(
        verbose_name=_("is pretested"),
        help_text=_("Whether this submission was ran only on pretests."),
        default=False,
    )
    is_result_hidden = models.BooleanField(
        default=False,
        verbose_name=_("hide result"),
        help_text=_("Whether the contest problem hides this submission's result."),
    )

    def save(self, *args, **kwargs):
        if self.problem_id:
            self.is_result_hidden = self.problem.is_result_hidden
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {
                    "is_result_hidden"
                }
        super().save(*args, **kwargs)
        # Invalidate the user count cache when a submission is added or updated
        get_contest_problem_user_count.dirty(self.problem.contest_id)

    save.alters_data = True

    def delete(self, *args, **kwargs):
        contest_id = self.problem.contest_id
        super().delete(*args, **kwargs)
        # Invalidate the cache when a submission is deleted
        get_contest_problem_user_count.dirty(contest_id)

    delete.alters_data = True

    class Meta:
        verbose_name = _("contest submission")
        verbose_name_plural = _("contest submissions")
        indexes = [
            models.Index(
                fields=["is_result_hidden", "-submission"],
                name="judge_csub_hidden_sub_idx",
            ),
        ]


class Rating(models.Model):
    user = models.ForeignKey(
        Profile, verbose_name=_("user"), related_name="ratings", on_delete=CASCADE
    )
    contest = models.ForeignKey(
        Contest, verbose_name=_("contest"), related_name="ratings", on_delete=CASCADE
    )
    participation = models.OneToOneField(
        ContestParticipation,
        verbose_name=_("participation"),
        related_name="rating",
        on_delete=CASCADE,
    )
    rank = models.IntegerField(verbose_name=_("rank"))
    rating = models.IntegerField(verbose_name=_("rating"))
    mean = models.FloatField(verbose_name=_("raw rating"))
    performance = models.FloatField(verbose_name=_("contest performance"))
    last_rated = models.DateTimeField(db_index=True, verbose_name=_("last rated"))

    class Meta:
        unique_together = ("user", "contest")
        verbose_name = _("contest rating")
        verbose_name_plural = _("contest ratings")


class ContestMoss(models.Model):
    LANG_MAPPING = [
        ("C", MOSS_LANG_C),
        ("C++", MOSS_LANG_CC),
        ("Java", MOSS_LANG_JAVA),
        ("Python", MOSS_LANG_PYTHON),
        ("Pascal", MOSS_LANG_PASCAL),
    ]

    contest = models.ForeignKey(
        Contest, verbose_name=_("contest"), related_name="moss", on_delete=CASCADE
    )
    problem = models.ForeignKey(
        Problem, verbose_name=_("problem"), related_name="moss", on_delete=CASCADE
    )
    language = models.CharField(max_length=10)
    submission_count = models.PositiveIntegerField(default=0)
    url = models.URLField(null=True, blank=True)

    class Meta:
        unique_together = ("contest", "problem", "language")
        verbose_name = _("contest moss result")
        verbose_name_plural = _("contest moss results")


class ContestAIReport(models.Model):
    """Latest completed screen and a contest-wide reservation for each run."""

    contest = models.OneToOneField(Contest, on_delete=CASCADE, related_name="ai_report")
    request_id = models.UUIDField(null=True)
    requested_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True)
    model_digest = models.CharField(max_length=64, blank=True)

    @property
    def next_run_at(self):
        # Longer than the worker's 15-minute hard timeout. A lost job cannot
        # permanently lock a contest out of refreshing its report.
        return self.requested_at + timedelta(minutes=30)


class ContestAIResult(models.Model):
    class Decision(models.TextChoices):
        AI = "ai_like", _("AI-like")
        HISTORICAL = "historical_like", _("Historical-like")
        UNCERTAIN = "uncertain", _("Uncertain")
        INSUFFICIENT = "insufficient_evidence", _("Insufficient evidence")

    report = models.ForeignKey(
        ContestAIReport, related_name="results", on_delete=CASCADE
    )
    submission = models.ForeignKey(Submission, on_delete=CASCADE, related_name="+")
    decision = models.CharField(max_length=24, choices=Decision.choices)
    benchmark_probability = models.FloatField(null=True)

    class Meta:
        unique_together = ("report", "submission")


class ContestProblemClarification(models.Model):
    contest = models.ForeignKey(
        Contest,
        verbose_name=_("clarified contest"),
        on_delete=CASCADE,
        null=True,
        blank=True,
    )
    problem = models.ForeignKey(
        ContestProblem,
        verbose_name=_("clarified problem"),
        on_delete=CASCADE,
        null=True,
        blank=True,
    )
    description = models.TextField(verbose_name=_("clarification body"))
    date = models.DateTimeField(
        verbose_name=_("clarification timestamp"), auto_now_add=True
    )

    @classmethod
    def for_contest(cls, contest_id):
        return cls.objects.filter(
            Q(problem__contest_id=contest_id)
            | Q(contest_id=contest_id, problem__isnull=True)
        )

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        contest_id = self.contest_id
        if contest_id is None and self.problem_id is not None:
            contest_id = self.problem.contest_id
        if contest_id is not None:
            get_recent_contest_clarification_data.dirty(contest_id)
            get_latest_contest_clarification_id.dirty(contest_id)

    save.alters_data = True


@cache_wrapper(
    prefix="contest_latest_clarification", timeout=CONTEST_CLARIFICATION_CACHE_SECONDS
)
def get_latest_contest_clarification_id(contest_id):
    # Background tabs may sleep through the entire recent-message window.
    return (
        ContestProblemClarification.for_contest(contest_id)
        .order_by("-pk")
        .values_list("pk", flat=True)
        .first()
        or 0
    )


@cache_wrapper(
    prefix="ccrp2",
    timeout=CONTEST_CLARIFICATION_CACHE_SECONDS,
    expected_type=list,
)
def get_recent_contest_clarification_data(contest_id):
    last_poll_window = timezone.now() - timezone.timedelta(
        minutes=CONTEST_CLARIFICATION_POLL_MINUTES
    )
    queryset = (
        ContestProblemClarification.for_contest(contest_id)
        .filter(date__gte=last_poll_window)
        .select_related("problem__problem")
    )

    clarifications = list(queryset)
    problem_order_by_id = {}
    if any(clarification.problem_id for clarification in clarifications):
        problem_order_by_id = {
            contest_problem_id: index
            for index, contest_problem_id in enumerate(
                ContestProblem.objects.filter(contest_id=contest_id)
                .order_by("order", "id")
                .values_list("id", flat=True)
            )
        }

    data = []
    for clarification in clarifications:
        if clarification.problem_id:
            data.append(
                {
                    "id": clarification.pk,
                    "contest_wide": False,
                    "problem_index": problem_order_by_id[clarification.problem_id],
                    "problem__name": clarification.problem.problem.name,
                    "description": clarification.description,
                }
            )
        else:
            data.append(
                {
                    "id": clarification.pk,
                    "contest_wide": True,
                    "problem_index": None,
                    "problem__name": "",
                    "description": clarification.description,
                }
            )
    return data


class ContestsSummary(models.Model):
    contests = models.ManyToManyField(
        Contest,
    )
    scores = models.JSONField(
        null=True,
        blank=True,
    )
    key = models.CharField(
        max_length=20,
        unique=True,
    )
    results = models.JSONField(null=True, blank=True)

    class Meta:
        verbose_name = _("contests summary")
        verbose_name_plural = _("contests summaries")

    def __str__(self):
        return self.key

    def get_absolute_url(self):
        return reverse("contests_summary", args=[self.key])


class OfficialContestCategory(models.Model):
    name = models.CharField(
        max_length=50, verbose_name=_("official contest category"), unique=True
    )

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = _("official contest category")
        verbose_name_plural = _("official contest categories")


class OfficialContestLocation(models.Model):
    name = models.CharField(
        max_length=50, verbose_name=_("official contest location"), unique=True
    )

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = _("official contest location")
        verbose_name_plural = _("official contest locations")


class OfficialContest(models.Model):
    contest = models.OneToOneField(
        Contest,
        verbose_name=_("contest"),
        related_name="official",
        on_delete=CASCADE,
    )
    category = models.ForeignKey(
        OfficialContestCategory,
        verbose_name=_("contest category"),
        on_delete=CASCADE,
    )
    year = models.PositiveIntegerField(verbose_name=_("year"))
    location = models.ForeignKey(
        OfficialContestLocation,
        verbose_name=_("contest location"),
        on_delete=CASCADE,
    )

    class Meta:
        verbose_name = _("official contest")
        verbose_name_plural = _("official contests")


@cache_wrapper(prefix="contest_problem_points", expected_type=dict)
def get_contest_problem_points(contest_id):
    return {
        cp["problem_id"]: cp["points"]
        for cp in ContestProblem.objects.filter(contest_id=contest_id).values(
            "problem_id", "points"
        )
    }


@cache_wrapper(prefix="contest_problem_id", expected_type=list)
def get_contest_problem_ids(contest_id):
    """
    Get a list of problem IDs for a given contest.

    Args:
        contest_id: The ID of the contest

    Returns:
        A list of problem IDs associated with the contest (excludes quiz-only entries)
    """
    return list(
        ContestProblem.objects.filter(contest_id=contest_id, problem_id__isnull=False)
        .order_by("order")
        .values_list("problem_id", flat=True)
    )


@cache_wrapper(prefix="contest_problem_user_count", expected_type=dict)
def get_contest_problem_user_count(contest_id):
    """
    Get the number of unique users who submitted to each problem in a contest.

    Args:
        contest_id: The ID of the contest

    Returns:
        A dictionary mapping problem_id to the count of users who submitted
    """
    user_counts = (
        ContestProblem.objects.filter(contest_id=contest_id)
        .annotate(user_count=Count("submission__participation", distinct=True))
        .values("problem_id", "user_count")
    )

    return {item["problem_id"]: item["user_count"] for item in user_counts}


def _get_contest_organization_ids_batch(args_list):
    """
    Batch function to get organization IDs for multiple contests efficiently.

    Args:
        args_list: List of tuples, each containing a single contest_id

    Returns:
        List of organization ID lists, one for each contest_id in args_list
    """
    # Extract contest IDs from args_list
    contest_ids = [args[0] for args in args_list]

    # Direct query to the through table to avoid JOIN
    through_model = Contest.organizations.through
    query = through_model.objects.filter(contest_id__in=contest_ids)

    # Group organization IDs by contest ID
    contest_orgs = {}
    for contest_id, org_id in query.values_list("contest_id", "organization_id"):
        if contest_id not in contest_orgs:
            contest_orgs[contest_id] = []
        contest_orgs[contest_id].append(org_id)

    # Return results in the same order as input contest_ids
    results = []
    for contest_id in contest_ids:
        results.append(contest_orgs.get(contest_id, []))

    return results


@cache_wrapper(
    prefix="Cgoi", expected_type=list, batch_fn=_get_contest_organization_ids_batch
)
def _get_contest_organization_ids(contest_id):
    """Get organization IDs for a contest"""
    results = _get_contest_organization_ids_batch([(contest_id,)])
    return results[0]


@cache_wrapper(prefix="RTG_range", expected_type=dict, timeout=86400)
def get_global_rating_range():
    """
    Get the global minimum and maximum rating values.

    Returns:
        A dictionary with keys 'rating__min' and 'rating__max'.
    """
    return Rating.objects.aggregate(Min("rating"), Max("rating"))
