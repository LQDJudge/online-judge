from operator import mul
import os
from datetime import datetime

from django.conf import settings
from django.contrib.auth.models import User
from django.core.validators import RegexValidator
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db.models import Exists, Max, OuterRef, Q, CASCADE
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _

from fernet_fields import EncryptedCharField
from sortedm2m.fields import SortedManyToManyField

from judge.models.choices import ACE_THEMES, TIMEZONE
from judge.models.runtime import Language
from judge.models.official_school import OfficialSchool
from judge.ratings import rating_class
from judge.caching import cache_wrapper, CacheableModel
from judge.utils.files import generate_secure_filename

from typing import Optional

__all__ = [
    "Organization",
    "Profile",
    "OrganizationRequest",
    "Friend",
    "OrganizationModerationLog",
    "ProfileModerationCase",
    "UsernameModerationCase",
    "DYNAMIC_EFFECT_CHOICES",
]

TSHIRT_SIZES = (
    ("S", "Small (S)"),
    ("M", "Medium (M)"),
    ("L", "Large (L)"),
    ("XL", "Extra Large (XL)"),
    ("XXL", "2 Extra Large (XXL)"),
)

DYNAMIC_EFFECT_CHOICES = (
    ("none", _("None")),
    ("snowflakes", _("Snowflakes")),
    ("snow", _("Snow")),
    ("cherry_blossoms", _("Cherry Blossoms")),
    ("red_poinciana", _("Red Poinciana")),
    ("rain", _("Rain")),
    ("fireflies", _("Fireflies")),
    ("lunar_new_year", _("Lunar New Year")),
)


class EncryptedNullCharField(EncryptedCharField):
    def get_prep_value(self, value):
        if not value:
            return None
        return super(EncryptedNullCharField, self).get_prep_value(value)


def profile_image_path(profile, filename):
    new_filename = generate_secure_filename(filename, f"user_{profile.id}")
    return os.path.join(settings.DMOJ_PROFILE_IMAGE_ROOT, new_filename)


def profile_background_path(profile, filename):
    new_filename = generate_secure_filename(filename, f"bg_user_{profile.id}")
    return os.path.join(settings.DMOJ_PROFILE_IMAGE_ROOT, new_filename)


def organization_image_path(organization, filename):
    new_filename = generate_secure_filename(filename, f"organization_{organization.id}")
    return os.path.join(settings.DMOJ_ORGANIZATION_IMAGE_ROOT, new_filename)


def organization_cover_image_path(organization, filename):
    new_filename = generate_secure_filename(
        filename, f"cover_organization_{organization.id}"
    )
    return os.path.join(settings.DMOJ_ORGANIZATION_IMAGE_ROOT, new_filename)


class OrganizationQuerySet(models.QuerySet):
    def update(self, **kwargs):
        reopening = any(
            key in kwargs and kwargs[key] is not False
            for key in ("is_open", "is_community")
        )
        if reopening and self.filter(official_school__isnull=False).exists():
            raise ValidationError(
                _("Official schools must remain closed and non-community.")
            )
        return super().update(**kwargs)


class Organization(CacheableModel):
    objects = OrganizationQuerySet.as_manager()
    name = models.CharField(max_length=128, verbose_name=_("organization title"))
    slug = models.SlugField(
        max_length=128,
        verbose_name=_("organization slug"),
        help_text=_("Organization name shown in URL"),
        unique=True,
        validators=[
            RegexValidator("^[-a-zA-Z0-9]+$", _("Only alphanumeric and hyphens"))
        ],
    )
    short_name = models.CharField(
        max_length=20,
        verbose_name=_("short name"),
        help_text=_("Displayed beside user name during contests"),
    )
    about = models.CharField(
        max_length=10000, verbose_name=_("organization description")
    )
    registrant = models.ForeignKey(
        "Profile",
        verbose_name=_("registrant"),
        on_delete=models.CASCADE,
        related_name="registrant+",
        help_text=_("User who registered this organization"),
    )
    admins = models.ManyToManyField(
        "Profile",
        verbose_name=_("administrators"),
        related_name="admin_of",
        help_text=_("Those who can edit this organization"),
    )
    creation_date = models.DateTimeField(
        verbose_name=_("creation date"), auto_now_add=True
    )
    is_open = models.BooleanField(
        verbose_name=_("is open organization?"),
        help_text=_("Allow joining organization"),
        default=True,
    )
    slots = models.IntegerField(
        verbose_name=_("maximum size"),
        null=True,
        blank=True,
        help_text=_(
            "Maximum amount of users in this organization, "
            "only applicable to private organizations"
        ),
    )
    access_code = models.CharField(
        max_length=7,
        help_text=_("Student access code"),
        verbose_name=_("access code"),
        null=True,
        blank=True,
    )
    organization_image = models.ImageField(
        upload_to=organization_image_path,
        null=True,
        blank=True,
        verbose_name=_("Organization image"),
    )
    cover_image = models.ImageField(
        upload_to=organization_cover_image_path,
        null=True,
        blank=True,
        verbose_name=_("Cover image"),
    )
    is_community = models.BooleanField(
        default=False,
        verbose_name=_("community"),
        help_text=_(
            "Communities are always open and focus on discussions rather than contests/problems"
        ),
    )
    moderators = models.ManyToManyField(
        "Profile",
        verbose_name=_("moderators"),
        related_name="moderated_organizations",
        blank=True,
        help_text=_("Moderators can approve/reject posts and manage comments"),
    )

    @classmethod
    def get_cached_dict(cls, org_id):
        return _get_organization(org_id)

    @classmethod
    def dirty_cache(cls, *ids):
        id_list = [(id,) for id in ids]
        _get_organization.dirty_multi(id_list)
        Organization.get_member_ids.dirty_multi(id_list)
        Organization.get_admin_ids.dirty_multi(id_list)
        Organization.get_moderator_ids.dirty_multi(id_list)

    def __contains__(self, item):
        if isinstance(item, int):
            return item in self.get_member_ids()
        elif isinstance(item, Profile):
            return item.id in self.get_member_ids()
        else:
            raise TypeError(
                "Organization membership test must be Profile or primany key"
            )

    def delete(self, *args, **kwargs):
        if OfficialSchool.objects.filter(pk=self.pk).exists():
            raise models.ProtectedError(
                _("Archive official schools instead of deleting them."), [self]
            )
        # Delete contests that only belong to this organization
        for contest in self.contest_set.all():
            if contest.organizations.count() == 1:
                contest.delete()

        # Delete problems that only belong to this organization
        for problem in self.problem_set.all():
            if problem.organizations.count() == 1:
                problem.delete()

        # Delete blog posts that only belong to this organization
        for post in self.blogpost_set.all():
            if post.organizations.count() == 1:
                post.delete()

        # Delete courses that only belong to this organization
        for course in self.course_set.all():
            if course.organizations.count() == 1:
                course.delete()

        member_args_list = [(profile_id,) for profile_id in self.get_member_ids()]
        Profile.get_organization_ids.dirty_multi(member_args_list)

        # Invalidate cache for all profiles that visited this organization
        visited_profile_ids = OrganizationProfile.objects.filter(
            organization=self
        ).values_list("profile_id", flat=True)
        visited_args_list = [(pid,) for pid in visited_profile_ids]
        _get_most_recent_organization_ids.dirty_multi(visited_args_list)

        super().delete(*args, **kwargs)

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("organization_home", args=(self.id, self.slug))

    def get_users_url(self):
        return reverse("organization_users", args=(self.id, self.slug))

    def get_problems_url(self):
        return reverse("organization_problems", args=(self.id, self.slug))

    def get_contests_url(self):
        return reverse("organization_contests", args=(self.id, self.slug))

    def get_submissions_url(self):
        return reverse("organization_submissions", args=(self.id, self.slug))

    def get_name(self):
        return self.get_cached_value("name")

    def has_school(self):
        # A freshly converted school's privacy must not depend on stale cache.
        return OfficialSchool.objects.filter(pk=self.pk).exists()

    def school_accessible_by(self, user):
        if not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return (
            Organization.objects.filter(pk=self.pk)
            .filter(
                models.Q(member__user_id=user.pk) | models.Q(admins__user_id=user.pk)
            )
            .exists()
        )

    def get_slug(self):
        return self.get_cached_value("slug")

    def get_short_name(self):
        return self.get_cached_value("short_name")

    def get_organization_image_url(self):
        return self.get_cached_value("organization_image_url")

    def get_cover_image_url(self):
        return self.get_cached_value("cover_image_url")

    @classmethod
    def get_cached_instances(cls, *ids):
        # Prefetch cache data and filter out deleted organizations
        cached_results = _get_organization.batch([(id,) for id in ids])
        return cls.instances_from_cached_results(ids, cached_results)

    @classmethod
    def visible_instances(cls, ids, user):
        organizations = cls.get_cached_instances(*ids)
        if user.is_authenticated and user.is_superuser:
            return organizations
        if not hasattr(user, "_all_official_school_ids"):
            user._all_official_school_ids = set(
                OfficialSchool.objects.values_list("pk", flat=True)
            )
        school_ids = user._all_official_school_ids & {org.pk for org in organizations}
        allowed = set()
        if school_ids and user.is_authenticated:
            # A user object is request-local; reuse the compact scope across cards.
            if not hasattr(user, "_visible_school_ids"):
                user._visible_school_ids = set(
                    cls.objects.filter(official_school__isnull=False)
                    .filter(
                        models.Q(member__user_id=user.pk)
                        | models.Q(admins__user_id=user.pk)
                    )
                    .values_list("pk", flat=True)
                )
            allowed = user._visible_school_ids
        return [
            org
            for org in organizations
            if org.pk not in school_ids or org.pk in allowed
        ]

    def is_admin(self, profile):
        return profile.id in self.get_admin_ids()

    def is_moderator(self, profile):
        return profile.id in self.get_moderator_ids()

    def can_moderate(self, profile):
        """Check if user can moderate (admin or moderator)"""
        if not profile:
            return False
        return self.is_admin(profile) or self.is_moderator(profile)

    @cache_wrapper(prefix="Orgai", expected_type=list, transaction_sensitive=True)
    def get_admin_ids(self):
        return list(self.admins.values_list("id", flat=True))

    @cache_wrapper(prefix="Orgmi2", expected_type=list, transaction_sensitive=True)
    def get_moderator_ids(self):
        return list(self.moderators.values_list("id", flat=True))

    @cache_wrapper(prefix="Orgmi", expected_type=list, transaction_sensitive=True)
    def get_member_ids(self):
        return list(self.members.values_list("id", flat=True))

    def is_member(self, profile):
        return profile in self

    def save(self, *args, **kwargs):
        # Communities are always open
        if self.is_community:
            self.is_open = True
        super().save(*args, **kwargs)

    class Meta:
        ordering = ["name"]
        permissions = (
            ("organization_admin", "Administer organizations"),
            ("edit_all_organization", "Edit all organizations"),
        )
        verbose_name = _("organization")
        verbose_name_plural = _("organizations")
        app_label = "judge"


class Profile(CacheableModel):
    user = models.OneToOneField(
        User, verbose_name=_("user associated"), on_delete=models.CASCADE
    )
    about = models.CharField(
        max_length=1000, verbose_name=_("self-description"), null=True, blank=True
    )
    timezone = models.CharField(
        max_length=50,
        verbose_name=_("location"),
        choices=TIMEZONE,
        default=settings.DEFAULT_USER_TIME_ZONE,
    )
    language = models.ForeignKey(
        "Language",
        verbose_name=_("preferred language"),
        on_delete=models.SET_DEFAULT,
        default=Language.get_default_language_pk,
    )
    points = models.FloatField(default=0)
    performance_points = models.FloatField(default=0)
    contribution_points = models.IntegerField(default=0, db_index=True)
    problem_count = models.IntegerField(default=0)
    ace_theme = models.CharField(max_length=30, choices=ACE_THEMES, default="github")
    last_access = models.DateTimeField(
        verbose_name=_("last access time"), default=now, db_index=True
    )
    ip = models.GenericIPAddressField(verbose_name=_("last IP"), blank=True, null=True)
    organizations = SortedManyToManyField(
        Organization,
        verbose_name=_("organization"),
        blank=True,
        related_name="members",
        related_query_name="member",
    )
    display_rank = models.CharField(
        max_length=10,
        default="user",
        verbose_name=_("display rank"),
        choices=(
            ("user", "Normal User"),
            ("setter", "Problem Setter"),
            ("admin", "Admin"),
        ),
        db_index=True,
    )
    mute = models.BooleanField(
        verbose_name=_("chat mute"),
        help_text=_("Prevents the user from using chat and comments."),
        default=False,
    )
    mute_until = models.DateTimeField(
        verbose_name=_("muted until"),
        null=True,
        blank=True,
        help_text=_("If set, the mute expires at this time."),
    )
    mute_reason = models.TextField(
        verbose_name=_("mute reason"),
        blank=True,
        help_text=_("Reason shown to the muted user."),
    )
    is_unlisted = models.BooleanField(
        verbose_name=_("unlisted user"),
        help_text=_("User will not be ranked."),
        default=False,
    )
    rating = models.IntegerField(null=True, default=None, db_index=True)
    current_contest = models.OneToOneField(
        "ContestParticipation",
        verbose_name=_("current contest"),
        null=True,
        blank=True,
        related_name="+",
        on_delete=models.SET_NULL,
    )
    is_totp_enabled = models.BooleanField(
        verbose_name=_("2FA enabled"),
        default=False,
        help_text=_("check to enable TOTP-based two factor authentication"),
    )
    totp_key = EncryptedNullCharField(
        max_length=32,
        null=True,
        blank=True,
        verbose_name=_("TOTP key"),
        help_text=_("32 character base32-encoded key for TOTP"),
        validators=[
            RegexValidator("^$|^[A-Z2-7]{32}$", _("TOTP key must be empty or base32"))
        ],
    )
    notes = models.TextField(
        verbose_name=_("internal notes"),
        null=True,
        blank=True,
        help_text=_("Notes for administrators regarding this user."),
    )
    profile_image = models.ImageField(
        upload_to=profile_image_path,
        null=True,
        blank=True,
        verbose_name=_("Profile image"),
    )
    background_image = models.ImageField(
        upload_to=profile_background_path,
        null=True,
        blank=True,
        verbose_name=_("Background image"),
    )
    dynamic_effect = models.CharField(
        max_length=30,
        choices=DYNAMIC_EFFECT_CHOICES,
        default="none",
        verbose_name=_("Dynamic effect"),
    )

    @classmethod
    def get_cached_dict(cls, profile_id):
        return _get_profile(profile_id)

    @classmethod
    def get_cached_instances(cls, *ids):
        # Prefetch cache data and filter out deleted profiles
        cached_results = _get_profile.batch([(id,) for id in ids])
        return cls.instances_from_cached_results(ids, cached_results)

    @classmethod
    def prefetch_cache_about(cls, *ids):
        """Prefetch the about field for multiple profiles"""
        _get_about.batch([(id,) for id in ids])

    @classmethod
    def prefetch_cache_public_identity(cls, *ids):
        """Prefetch public identity flags for multiple profiles"""
        get_profile_public_identity.batch([(id,) for id in ids])

    @classmethod
    def prefetch_cache_last_access(cls, *ids):
        get_profile_last_access.batch([(id,) for id in ids])

    @classmethod
    def dirty_cache(cls, *ids):
        id_list = [(id,) for id in ids]
        _get_profile.dirty_multi(id_list)
        get_profile_last_access.dirty_multi(id_list)
        _get_about.dirty_multi(id_list)

    @cached_property
    def organization(self):
        # We do this to take advantage of prefetch_related
        orgs = self.organizations.all()
        return orgs[0] if orgs else None

    @cached_property
    def username(self):
        return self.get_username()

    @cached_property
    def first_name(self):
        return self.get_first_name()

    @cached_property
    def last_name(self):
        return self.get_last_name()

    @cached_property
    def email(self):
        return self.get_email()

    def get_username(self):
        return self.get_cached_value("username")

    def get_first_name(self):
        return self.get_cached_value("first_name")

    def get_last_name(self):
        return self.get_cached_value("last_name")

    def get_email(self):
        return self.get_cached_value("email")

    def get_public_username(self, viewer=None):
        if self.should_hide_public_identity(viewer):
            return _("Disabled user")
        return self.get_username()

    def should_hide_public_identity(self, viewer=None):
        if viewer is not None and getattr(viewer, "is_authenticated", False):
            if viewer.is_staff or viewer.is_superuser:
                return False
        identity = get_profile_public_identity(self.id)
        return identity.get("public_identity_hidden", False)

    def is_disabled(self):
        return not get_profile_public_identity(self.id).get("is_active", True)

    def get_mute(self):
        return self.get_cached_value("mute")

    def get_display_rank(self):
        return self.get_cached_value("display_rank")

    def get_rating(self):
        return self.get_cached_value("rating")

    def get_profile_image_url(self):
        return self.get_cached_value("profile_image_url")

    def get_about(self):
        return _get_about(self.id)

    def get_points(self):
        return self.get_cached_value("points")

    def get_problem_count(self):
        return self.get_cached_value("problem_count")

    def get_performance_points(self):
        return self.get_cached_value("performance_points")

    def get_contribution_points(self):
        return self.get_cached_value("contribution_points")

    def get_last_access(self):
        return get_profile_last_access(self.id)

    def get_num_unseen_notifications(self):
        from judge.models.notification import unseen_notifications_count

        return unseen_notifications_count(self)

    def get_num_unread_chat_boxes(self):
        from chat_box.utils import get_unread_boxes

        return get_unread_boxes(self)

    @cache_wrapper(prefix="Pgoi", expected_type=list, transaction_sensitive=True)
    def get_organization_ids(self):
        return list(self.organizations.values_list("id", flat=True))

    def get_content_organizations(self):
        """Student membership plus school administration, without changing either."""
        return Organization.objects.filter(
            models.Q(pk__in=self.organizations.values("pk"))
            | models.Q(
                pk__in=self.admin_of.filter(official_school__isnull=False).values("pk")
            )
        )

    @cache_wrapper(prefix="Pgoai", expected_type=list, transaction_sensitive=True)
    def get_admin_organization_ids(self):
        return list(self.admin_of.values_list("id", flat=True))

    def get_organizations(self):
        organization_ids = self.get_organization_ids()
        return Organization.get_cached_instances(*organization_ids)

    _pp_table = [pow(settings.DMOJ_PP_STEP, i) for i in range(settings.DMOJ_PP_ENTRIES)]

    def calculate_points(self, table=_pp_table):
        from judge.models import Problem

        public_problems = Problem.get_public_problems()
        data = (
            public_problems.filter(
                submission__user=self, submission__points__isnull=False
            )
            .annotate(max_points=Max("submission__points"))
            .order_by("-max_points")
            .values_list("max_points", flat=True)
            .filter(max_points__gt=0)
        )
        extradata = (
            public_problems.filter(submission__user=self, submission__result="AC")
            .values("id")
            .distinct()
            .count()
        )
        bonus_function = settings.DMOJ_PP_BONUS_FUNCTION
        points = sum(data)
        problems = len(data)
        entries = min(len(data), len(table))
        pp = sum(map(mul, table[:entries], data[:entries])) + bonus_function(extradata)
        if (
            self.points != points
            or problems != self.problem_count
            or self.performance_points != pp
        ):
            self.points = points
            self.problem_count = problems
            self.performance_points = pp
            self.save(update_fields=["points", "problem_count", "performance_points"])
        return points

    calculate_points.alters_data = True

    def lock_current_contest_id(self):
        """Serialize participation changes and contest writes in an atomic block."""
        return (
            Profile.objects.select_for_update()
            .values_list("current_contest_id", flat=True)
            .get(pk=self.pk)
        )

    lock_current_contest_id.alters_data = True

    def remove_contest(self):
        self.current_contest = None
        self.save()

    remove_contest.alters_data = True

    def update_contest(self):
        from judge.models import ContestParticipation

        try:
            contest = self.current_contest
            if contest is not None and (
                contest.ended or not contest.contest.is_accessible_by(self.user)
            ):
                self.remove_contest()
        except ContestParticipation.DoesNotExist:
            self.remove_contest()

    update_contest.alters_data = True

    def get_absolute_url(self):
        return reverse("user_page", args=(self.get_username(),))

    def __str__(self):
        return self.get_username()

    @classmethod
    def get_user_css_class(
        cls, display_rank, rating, rating_colors=settings.DMOJ_RATING_COLORS
    ):
        if rating_colors:
            return "rating %s %s" % (
                rating_class(rating) if rating is not None else "rate-none",
                display_rank,
            )
        return display_rank

    @cached_property
    def css_class(self):
        return self.get_user_css_class(self.get_display_rank(), self.get_rating())

    def get_following_ids(
        self, include_self=False
    ):  # list of ids of users who follow this user
        res = _get_following_ids(self.id)
        if include_self:
            res.append(self.id)
        return res

    def get_follower_ids(self):  # list of ids of users who follow this user
        return _get_follower_ids(self.id)

    def is_followed_by(self, profile):
        if not profile:
            return False
        return profile.id in self.get_follower_ids()

    def can_edit_organization(self, org):
        if not self.user.is_authenticated:
            return False
        return org.is_admin(self) or self.user.is_superuser

    @classmethod
    def eligible_for_standings(cls):
        return cls.objects.filter(user__is_active=True, is_unlisted=False)

    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields")
        listing_changed = not self._state.adding and (
            "is_unlisted" in fields
            if fields is not None
            else "is_unlisted" in self.__dict__
            and Profile.objects.filter(pk=self.pk)
            .exclude(is_unlisted=self.is_unlisted)
            .exists()
        )
        super().save(*args, **kwargs)
        if listing_changed:
            invalidate_top_users_on_commit([self.pk])

    class Meta:
        indexes = [
            models.Index(fields=["is_unlisted", "performance_points"]),
            models.Index(fields=["is_unlisted", "problem_count"]),
            models.Index(fields=["is_unlisted", "rating"]),
            models.Index(fields=["is_unlisted", "contribution_points"]),
            models.Index(fields=["is_unlisted", "points"]),
        ]
        permissions = (
            ("test_site", "Shows in-progress development stuff"),
            ("totp", "Edit TOTP settings"),
            ("use_ai_features", "Use AI features"),
        )
        verbose_name = _("user profile")
        verbose_name_plural = _("user profiles")


def get_rating_rank(profile):
    return get_standings_rank(profile, "rating")


def get_points_rank(profile):
    return get_standings_rank(profile, "performance_points", include_zero=True)


def get_contribution_rank(profile):
    return get_standings_rank(profile, "contribution_points")


def get_standings_rank(profile, field, *, include_zero=False):
    eligible = Profile.eligible_for_standings()
    value = eligible.filter(pk=profile.pk).values_list(field, flat=True).first()
    if value or (include_zero and value == 0):
        return eligible.filter(**{f"{field}__gt": value}).count() + 1


class ProfileInfo(models.Model):
    profile = models.OneToOneField(
        Profile,
        verbose_name=_("profile associated"),
        on_delete=models.CASCADE,
        related_name="info",
    )
    tshirt_size = models.CharField(
        max_length=5,
        choices=TSHIRT_SIZES,
        verbose_name=_("t-shirt size"),
        null=True,
        blank=True,
    )
    date_of_birth = models.DateField(
        verbose_name=_("date of birth"),
        null=True,
        blank=True,
    )
    address = models.CharField(
        max_length=255,
        verbose_name=_("address"),
        null=True,
        blank=True,
    )

    def __str__(self):
        return f"{self.profile.get_username()}'s Info"


class OrganizationRequest(models.Model):
    user = models.ForeignKey(
        Profile,
        verbose_name=_("user"),
        related_name="requests",
        on_delete=models.CASCADE,
    )
    organization = models.ForeignKey(
        Organization,
        verbose_name=_("organization"),
        related_name="requests",
        on_delete=models.CASCADE,
    )
    time = models.DateTimeField(verbose_name=_("request time"), auto_now_add=True)
    state = models.CharField(
        max_length=1,
        verbose_name=_("state"),
        choices=(
            ("P", "Pending"),
            ("A", "Approved"),
            ("R", "Rejected"),
        ),
    )
    reason = models.TextField(verbose_name=_("reason"))

    class Meta:
        verbose_name = _("organization join request")
        verbose_name_plural = _("organization join requests")


class Friend(models.Model):
    users = models.ManyToManyField(Profile)
    current_user = models.ForeignKey(
        Profile,
        related_name="following_users",
        on_delete=CASCADE,
    )

    @classmethod
    def make_follow(cls, from_profile, to_profile):
        friend, created = cls.objects.get_or_create(current_user=from_profile)
        friend.users.add(to_profile)
        _get_follower_ids.dirty(to_profile.id)
        _get_following_ids.dirty(from_profile.id)

    @classmethod
    def remove_follow(cls, from_profile, to_profile):
        friend, created = cls.objects.get_or_create(current_user=from_profile)
        friend.users.remove(to_profile)
        _get_follower_ids.dirty(to_profile.id)
        _get_following_ids.dirty(from_profile.id)

    @classmethod
    def toggle_follow(cls, from_profile, to_profile):
        if to_profile.is_followed_by(from_profile):
            cls.remove_follow(from_profile, to_profile)
        else:
            cls.make_follow(from_profile, to_profile)

    def __str__(self):
        return str(self.current_user)


class OrganizationProfile(models.Model):
    profile = models.ForeignKey(
        Profile,
        verbose_name=_("user"),
        related_name="last_visit",
        on_delete=models.CASCADE,
        db_index=False,
    )
    organization = models.ForeignKey(
        Organization,
        verbose_name=_("organization"),
        related_name="last_vist",
        on_delete=models.CASCADE,
    )
    last_visit_time = models.DateTimeField(
        verbose_name=_("last visit"),
        default=now,
    )

    @classmethod
    def add_organization(cls, profile, organization):
        orgs = _get_most_recent_organization_ids(profile)
        if orgs and orgs[0] == organization.id:
            return
        visit_time = now()
        updated = cls.objects.filter(
            profile=profile,
            organization=organization,
        ).update(last_visit_time=visit_time)
        if updated > 1:
            visit_ids = list(
                cls.objects.filter(profile=profile, organization=organization)
                .order_by("-last_visit_time", "-id")
                .values_list("id", flat=True)
            )
            cls.objects.filter(id__in=visit_ids[1:]).delete()
        elif updated == 0:
            try:
                with transaction.atomic():
                    cls.objects.create(
                        profile=profile,
                        organization=organization,
                        last_visit_time=visit_time,
                    )
            except IntegrityError:
                cls.objects.filter(
                    profile=profile,
                    organization=organization,
                ).update(last_visit_time=visit_time)
        _get_most_recent_organization_ids.dirty(profile)

    @classmethod
    def get_most_recent_organizations(cls, profile):
        if profile is None:
            return []
        org_ids = _get_most_recent_organization_ids(profile)
        return Organization.visible_instances(org_ids, profile.user)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["profile", "organization"],
                name="unique_organization_profile_visit",
            )
        ]


@cache_wrapper("OPgmroid", expected_type=list)
def _get_most_recent_organization_ids(profile):
    return list(
        OrganizationProfile.objects.filter(profile=profile)
        .order_by("-last_visit_time")
        .values_list("organization_id", flat=True)[:5]
    )


def _get_profile_batch(args_list):
    # args_list = [(profile_id1, ), (profile_id2, ), ...]
    profile_ids = [args[0] for args in args_list]

    profiles = (
        Profile.objects.filter(id__in=profile_ids)
        .select_related("user")
        .defer("about")
        .annotate(
            public_identity_hidden_cached=Exists(
                UsernameModerationCase.objects.filter(
                    user_id=OuterRef("user_id"),
                    public_identity_hidden=True,
                )
            )
        )
    )

    profile_dict = {}
    for profile in profiles:
        profile_id = profile.id
        profile_dict[profile_id] = {
            "email": profile.user.email,
            "username": profile.user.username,
            "is_active": profile.user.is_active,
            "public_identity_hidden": profile.public_identity_hidden_cached,
            "mute": profile.mute,
            "first_name": profile.user.first_name or None,
            "last_name": profile.user.last_name or None,
            "profile_image_url": (
                profile.profile_image.url if profile.profile_image else None
            ),
            "display_rank": profile.display_rank,
            "rating": profile.rating,
            "points": profile.points,
            "problem_count": profile.problem_count,
            "performance_points": profile.performance_points,
            "contribution_points": profile.contribution_points,
        }
        # Remove None values to save cache space
        profile_dict[profile_id] = {
            k: v for k, v in profile_dict[profile_id].items() if v is not None
        }

    results = []
    for profile_id in profile_ids:
        if profile_id in profile_dict:
            results.append(profile_dict[profile_id])
        else:
            # Profile was deleted, return None (filtered out by get_cached_instances)
            results.append(None)

    return results


@cache_wrapper(prefix="Pgbi6", expected_type=dict, batch_fn=_get_profile_batch)
def _get_profile(profile_id):
    results = _get_profile_batch([(profile_id,)])
    return results[0]


def _get_profile_last_access_batch(args_list):
    """Batch function to get last_access for multiple profiles"""
    profile_ids = [args[0] for args in args_list]

    # Get last_access times for all profiles in one query
    last_access_dict = dict(
        Profile.objects.filter(id__in=profile_ids).values_list("id", "last_access")
    )

    # Return results in the same order as input
    results = []
    for profile_id in profile_ids:
        if profile_id in last_access_dict:
            results.append(last_access_dict[profile_id])
        else:
            # Return a default value if profile not found
            results.append(now())

    return results


@cache_wrapper(
    prefix="Pgla", expected_type=datetime, batch_fn=_get_profile_last_access_batch
)
def get_profile_last_access(profile_id):
    results = _get_profile_last_access_batch([(profile_id,)])
    return results[0]


def _get_about_batch(args_list):
    # args_list = [(profile_id1, ), (profile_id2, ), ...]
    profile_ids = [args[0] for args in args_list]

    abouts = {}
    for profile in Profile.objects.filter(id__in=profile_ids).values("id", "about"):
        abouts[profile["id"]] = profile["about"] or ""

    results = []
    for profile_id in profile_ids:
        if profile_id in abouts:
            results.append(abouts[profile_id])
        else:
            # Profile was deleted, return None
            results.append(None)

    return results


@cache_wrapper(prefix="Pgab", expected_type=str, batch_fn=_get_about_batch)
def _get_about(profile_id):
    results = _get_about_batch([(profile_id,)])
    return results[0]


@cache_wrapper(
    prefix="standings-top-rating",
    timeout=1800,
    expected_type=list,
    transaction_sensitive=True,
)
def _get_top_rating_profile_inner(organization_id):
    qs = (
        Profile.eligible_for_standings()
        .order_by("-rating")
        .values_list("id", flat=True)
    )
    if organization_id is not None:
        qs = qs.filter(organizations=organization_id)
    return list(qs[:10])


def get_top_rating_profile(organization_id=None):
    profile_ids = _get_top_rating_profile_inner(organization_id)
    return Profile.get_cached_instances(*profile_ids)


@cache_wrapper(
    prefix="standings-top-score",
    timeout=1800,
    expected_type=list,
    transaction_sensitive=True,
)
def _get_top_score_profile_inner(organization_id=None):
    qs = (
        Profile.eligible_for_standings()
        .order_by("-performance_points")
        .values_list("id", flat=True)
    )
    if organization_id is not None:
        qs = qs.filter(organizations=organization_id)
    return list(qs[:10])


def get_top_score_profile(organization_id=None):
    profile_ids = _get_top_score_profile_inner(organization_id)
    return Profile.get_cached_instances(*profile_ids)


@cache_wrapper(
    prefix="standings-top-contribution",
    timeout=1800,
    expected_type=list,
    transaction_sensitive=True,
)
def _get_top_contribution_profile_inner(organization_id=None):
    qs = (
        Profile.eligible_for_standings()
        .filter(contribution_points__gt=0)
        .order_by("-contribution_points")
    )
    if organization_id is not None:
        qs = qs.filter(organizations=organization_id)
    return list(qs.values_list("id", "contribution_points")[:10])


def get_top_contribution_profile(organization_id=None):
    results = _get_top_contribution_profile_inner(organization_id)
    if not results:
        return []
    profile_ids = [r[0] for r in results]
    scores = {r[0]: r[1] for r in results}
    profiles = Profile.get_cached_instances(*profile_ids)
    for profile in profiles:
        profile.contribution_points = scores.get(profile.id, 0)
    return profiles


def invalidate_top_users_on_commit(profile_ids):
    """Clear top-user lists for the site and the affected profiles' organizations."""

    def invalidate():
        scopes = [(None,)] + [
            (org_id,)
            for org_id in Profile.organizations.through.objects.filter(
                profile_id__in=profile_ids
            )
            .order_by()
            .values_list("organization_id", flat=True)
            .distinct()
        ]
        _get_top_rating_profile_inner.dirty_multi(scopes)
        _get_top_score_profile_inner.dirty_multi(scopes)
        _get_top_contribution_profile_inner.dirty_multi(scopes)

    transaction.on_commit(invalidate)


def _get_organization_batch(args_list):
    # args_list = [(org_id1, ), (org_id2, ), ...]
    org_ids = [args[0] for args in args_list]

    organizations = Organization.objects.filter(id__in=org_ids).only(
        "name", "slug", "short_name", "organization_image", "cover_image"
    )

    org_dict = {}
    for org in organizations:
        org_id = org.id
        org_dict[org_id] = {
            "name": org.name,
            "slug": org.slug,
            "short_name": org.short_name,
            "organization_image_url": (
                org.organization_image.url if org.organization_image else None
            ),
            "cover_image_url": (org.cover_image.url if org.cover_image else None),
        }
        org_dict[org_id] = {k: v for k, v in org_dict[org_id].items() if v is not None}

    results = []
    for org_id in org_ids:
        if org_id in org_dict:
            results.append(org_dict[org_id])
        else:
            # Organization was deleted, return None (filtered out by get_cached_instances)
            results.append(None)

    return results


@cache_wrapper(prefix="Ogoi", expected_type=dict, batch_fn=_get_organization_batch)
def _get_organization(org_id):
    results = _get_organization_batch([(org_id,)])
    return results[0]


def _get_profile_id_from_username_batch(args_list):
    # args_list = [(username1, ), (username2, ), ...]
    usernames = [args[0] for args in args_list]

    # Get profile id and username mappings
    username_to_id = dict(
        Profile.objects.filter(user__username__in=usernames).values_list(
            "user__username", "id"
        )
    )

    # Return results in the same order as input usernames
    results = []
    for username in usernames:
        if username in username_to_id:
            results.append(username_to_id[username])
        else:
            results.append(None)

    return results


@cache_wrapper(
    prefix="gpifu",
    expected_type=Optional[int],
    batch_fn=_get_profile_id_from_username_batch,
)
def get_profile_id_from_username(username):
    results = _get_profile_id_from_username_batch([(username,)])
    return results[0]


def _get_profile_public_identity_batch(args_list):
    profile_ids = [args[0] for args in args_list]
    profiles = _get_profile.batch([(profile_id,) for profile_id in profile_ids])

    stale_profile_ids = [
        profile_id
        for profile_id, profile in zip(profile_ids, profiles)
        if profile is not None
        and ("is_active" not in profile or "public_identity_hidden" not in profile)
    ]
    stale_identities = {
        profile_id: {"is_active": False, "public_identity_hidden": False}
        for profile_id in stale_profile_ids
    }
    if stale_profile_ids:
        stale_identities.update(
            {
                row["id"]: {
                    "is_active": row["user__is_active"],
                    "public_identity_hidden": row["public_identity_hidden_cached"],
                }
                for row in (
                    Profile.objects.filter(id__in=stale_profile_ids)
                    .annotate(
                        public_identity_hidden_cached=Exists(
                            UsernameModerationCase.objects.filter(
                                user_id=OuterRef("user_id"),
                                public_identity_hidden=True,
                            )
                        )
                    )
                    .values("id", "user__is_active", "public_identity_hidden_cached")
                )
            }
        )

    return [
        (
            stale_identities[profile_id]
            if profile_id in stale_identities
            else (
                {
                    "is_active": profile["is_active"],
                    "public_identity_hidden": profile["public_identity_hidden"],
                }
                if profile is not None
                else {"is_active": False, "public_identity_hidden": False}
            )
        )
        for profile_id, profile in zip(profile_ids, profiles)
    ]


@cache_wrapper(
    prefix="Ppubid2",
    expected_type=dict,
    batch_fn=_get_profile_public_identity_batch,
)
def get_profile_public_identity(profile_id):
    data = _get_profile_public_identity_batch([(profile_id,)])[0]
    return {
        "is_active": data["is_active"],
        "public_identity_hidden": data["public_identity_hidden"],
    }


def dirty_profile_public_identity_for_user(user_id, profile_id=None):
    if profile_id is None:
        profile_id = (
            Profile.objects.filter(user_id=user_id).values_list("id", flat=True).first()
        )
    if profile_id is not None:
        get_profile_public_identity.dirty(profile_id)
        Profile.dirty_cache(profile_id)


@cache_wrapper(prefix="Pgfids", expected_type=list)
def _get_follower_ids(profile_id):
    """Get a list of profile IDs that follow the given profile"""
    followers = []
    for friend in Friend.objects.filter(users__id=profile_id).select_related(
        "current_user"
    ):
        followers.append(friend.current_user.id)
    return followers


@cache_wrapper(prefix="Pgfgids2", expected_type=list)
def _get_following_ids(profile_id):
    """Get a list of profile IDs that given profile is following"""
    return list(
        Friend.objects.filter(current_user=profile_id).values_list(
            "users__id", flat=True
        )
    )


class OrganizationModerationLog(models.Model):
    """
    Logs all moderation actions for organizations - both automated (LLM) and human.
    """

    ACTIONS = (
        ("hide_comment", _("Hide Comment")),
        ("unhide_comment", _("Unhide Comment")),
        ("keep_comment", _("Keep Comment")),
        ("approve_post", _("Approve Post")),
        ("reject_post", _("Reject Post")),
        ("skip", _("Skipped")),
    )

    organization = models.ForeignKey(
        Organization,
        on_delete=CASCADE,
        related_name="moderation_logs",
        verbose_name=_("organization"),
    )
    moderator = models.ForeignKey(
        Profile,
        on_delete=CASCADE,
        null=True,
        blank=True,
        related_name="moderation_actions",
        verbose_name=_("moderator"),
        help_text=_("Null if action was automated by LLM"),
    )

    # Content reference using Django's ContentType framework
    content_type = models.ForeignKey(
        ContentType,
        on_delete=CASCADE,
        verbose_name=_("content type"),
    )
    object_id = models.PositiveIntegerField(verbose_name=_("object ID"))
    content_object = GenericForeignKey("content_type", "object_id")

    action = models.CharField(
        max_length=20,
        choices=ACTIONS,
        verbose_name=_("action"),
    )
    reason = models.TextField(
        blank=True,
        verbose_name=_("reason"),
        help_text=_("LLM explanation or moderator note"),
    )
    is_automated = models.BooleanField(
        default=False,
        verbose_name=_("automated"),
        help_text=_("True if action was taken by LLM"),
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name=_("created at"),
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["organization", "created_at"]),
            models.Index(fields=["content_type", "object_id"]),
        ]
        verbose_name = _("moderation log")
        verbose_name_plural = _("moderation logs")

    def __str__(self):
        moderator_name = self.moderator.username if self.moderator else "LLM"
        return f"{moderator_name} - {self.get_action_display()} - {self.created_at}"

    @classmethod
    def log_action(
        cls,
        organization,
        content_object,
        action,
        moderator=None,
        reason="",
        is_automated=False,
    ):
        """Helper method to create a moderation log entry and send notifications."""
        content_type = ContentType.objects.get_for_model(content_object)
        log_entry = cls.objects.create(
            organization=organization,
            moderator=moderator,
            content_type=content_type,
            object_id=content_object.id,
            action=action,
            reason=reason,
            is_automated=is_automated,
        )

        # Send notifications for moderation actions
        cls._send_moderation_notification(
            organization, content_object, action, moderator, is_automated
        )

        return log_entry

    @classmethod
    def _send_moderation_notification(
        cls, organization, content_object, action, moderator, is_automated
    ):
        """Send notifications for moderation actions."""
        # Import here to avoid circular imports
        from judge.models.notification import Notification, NotificationCategory

        # Determine who to notify and what category
        notify_user_ids = []
        category = None
        html_link = ""

        content_type_name = content_object.__class__.__name__.lower()

        if action == "hide_comment" and content_type_name == "comment":
            # Notify comment author
            if content_object.author:
                notify_user_ids = [content_object.author.id]
                category = NotificationCategory.HIDE_COMMENT
                html_link = f'<a href="{content_object.get_absolute_url()}">{organization.name}</a>'

        elif action == "approve_post" and content_type_name == "blogpost":
            # Notify post authors
            notify_user_ids = list(content_object.authors.values_list("id", flat=True))
            category = NotificationCategory.APPROVE_BLOG
            html_link = f'<a href="{content_object.get_absolute_url()}">{content_object.title}</a>'

        elif action == "reject_post" and content_type_name == "blogpost":
            # Notify post authors
            notify_user_ids = list(content_object.authors.values_list("id", flat=True))
            category = NotificationCategory.REJECT_BLOG
            # Post will be deleted, link to org instead
            html_link = f'<a href="{organization.get_absolute_url()}">{content_object.title} - {organization.name}</a>'

        if notify_user_ids and category:
            # Don't notify the moderator themselves
            author = moderator if not is_automated else None
            Notification.objects.bulk_create_notifications(
                user_ids=notify_user_ids,
                category=category,
                html_link=html_link,
                author=author,
            )


class UsernameModerationCase(models.Model):
    TARGET_USERNAME = "username"
    TARGET_ABOUT = "about"
    TARGET_CHOICES = (
        (TARGET_USERNAME, _("Username")),
        (TARGET_ABOUT, _("Self-description")),
    )

    STATUS_PENDING = "P"
    STATUS_REVIEWED = "R"
    STATUS_CHOICES = (
        (STATUS_PENDING, _("Pending")),
        (STATUS_REVIEWED, _("Reviewed")),
    )

    DECISION_PENDING = "pending"
    DECISION_ALLOW = "allow"
    DECISION_REVIEW = "review"
    DECISION_BLOCK = "block"
    DECISION_CHOICES = (
        (DECISION_PENDING, _("Pending")),
        (DECISION_ALLOW, _("Allow")),
        (DECISION_REVIEW, _("Needs review")),
        (DECISION_BLOCK, _("Block")),
    )

    CATEGORY_SAFE = "safe"
    CATEGORY_GAMBLING = "gambling"
    CATEGORY_OFFENSIVE = "offensive"
    CATEGORY_OBSCENE = "obscene"
    CATEGORY_IMPERSONATION = "impersonation"
    CATEGORY_SPAM = "spam"
    CATEGORY_OTHER = "other"
    CATEGORY_CHOICES = (
        (CATEGORY_SAFE, _("Safe")),
        (CATEGORY_GAMBLING, _("Gambling")),
        (CATEGORY_OFFENSIVE, _("Offensive")),
        (CATEGORY_OBSCENE, _("Obscene")),
        (CATEGORY_IMPERSONATION, _("Impersonation")),
        (CATEGORY_SPAM, _("Spam")),
        (CATEGORY_OTHER, _("Other")),
    )

    SOURCE_REGISTRATION = "registration"
    SOURCE_PROFILE_EDIT = "profile_edit"
    SOURCE_AUDIT = "audit"
    SOURCE_MANUAL = "manual"
    SOURCE_CHOICES = (
        (SOURCE_REGISTRATION, _("Registration")),
        (SOURCE_PROFILE_EDIT, _("Profile edit")),
        (SOURCE_AUDIT, _("Audit")),
        (SOURCE_MANUAL, _("Manual")),
    )

    user = models.ForeignKey(
        User,
        verbose_name=_("user"),
        related_name="username_moderation_cases",
        on_delete=CASCADE,
    )
    target = models.CharField(
        max_length=20,
        choices=TARGET_CHOICES,
        default=TARGET_USERNAME,
        db_index=True,
        verbose_name=_("target"),
    )
    username = models.CharField(max_length=150, verbose_name=_("username"))
    normalized_username = models.CharField(
        max_length=150, blank=True, verbose_name=_("normalized username")
    )
    value_snapshot = models.TextField(
        null=True, blank=True, verbose_name=_("value snapshot")
    )
    status = models.CharField(
        max_length=1,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        verbose_name=_("status"),
    )
    decision = models.CharField(
        max_length=20,
        choices=DECISION_CHOICES,
        default=DECISION_PENDING,
        db_index=True,
        verbose_name=_("decision"),
    )
    category = models.CharField(
        max_length=20,
        choices=CATEGORY_CHOICES,
        default=CATEGORY_OTHER,
        verbose_name=_("category"),
    )
    confidence = models.FloatField(null=True, blank=True, verbose_name=_("confidence"))
    reason = models.TextField(blank=True, verbose_name=_("reason"))
    raw_response = models.JSONField(
        null=True, blank=True, verbose_name=_("raw response")
    )
    source = models.CharField(
        max_length=20,
        choices=SOURCE_CHOICES,
        default=SOURCE_REGISTRATION,
        db_index=True,
        verbose_name=_("source"),
    )
    public_identity_hidden = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name=_("public identity hidden"),
        help_text=_("Show this account as Disabled user to normal visitors."),
    )
    is_automated = models.BooleanField(default=False, verbose_name=_("automated"))
    moderator = models.ForeignKey(
        Profile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="username_moderation_actions",
        verbose_name=_("moderator"),
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=_("created at"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=_("updated at"))
    decided_at = models.DateTimeField(
        null=True, blank=True, verbose_name=_("decided at")
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "decision", "created_at"]),
            models.Index(fields=["target", "status", "decision", "created_at"]),
            models.Index(fields=["user", "created_at"]),
            models.Index(fields=["category", "created_at"]),
        ]
        verbose_name = _("profile moderation case")
        verbose_name_plural = _("profile moderation cases")

    def __str__(self):
        return (
            f"{self.get_target_display()} - {self.username} - "
            f"{self.get_decision_display()}"
        )

    @property
    def display_value(self):
        return self.value_snapshot or self.username

    def save(self, *args, **kwargs):
        if not self.value_snapshot and self.target == self.TARGET_USERNAME:
            self.value_snapshot = self.username
        if self.target == self.TARGET_USERNAME and not self.normalized_username:
            self.normalized_username = self.username.casefold()
        super().save(*args, **kwargs)
        self._dirty_public_identity()

    def _dirty_public_identity(self):
        user = self._state.fields_cache.get("user")
        profile = user._state.fields_cache.get("profile") if user is not None else None
        dirty_profile_public_identity_for_user(
            self.user_id, profile_id=profile.pk if profile is not None else None
        )

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        self._dirty_public_identity()

    @classmethod
    def registration_blockers(cls):
        return cls.objects.filter(
            Q(public_identity_hidden=True)
            | Q(target=cls.TARGET_USERNAME, decision=cls.DECISION_BLOCK)
        )

    def allow(self, moderator=None):
        self.status = self.STATUS_REVIEWED
        self.decision = self.DECISION_ALLOW
        self.category = self.CATEGORY_SAFE
        if moderator is not None:
            self.moderator = moderator
        self.decided_at = now()
        self.save(
            update_fields=[
                "status",
                "decision",
                "category",
                "confidence",
                "reason",
                "raw_response",
                "is_automated",
                "moderator",
                "decided_at",
                "updated_at",
            ]
        )

    def disable_user(self, moderator=None, reason=None):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        if reason is not None:
            self.reason = reason
        self.status = self.STATUS_REVIEWED
        self.decision = self.DECISION_BLOCK
        self.public_identity_hidden = True
        self.moderator = moderator
        self.decided_at = now()
        self.save(
            update_fields=[
                "status",
                "decision",
                "category",
                "confidence",
                "reason",
                "raw_response",
                "public_identity_hidden",
                "is_automated",
                "moderator",
                "decided_at",
                "updated_at",
            ]
        )
        transaction.on_commit(self._dirty_public_identity)


ProfileModerationCase = UsernameModerationCase
