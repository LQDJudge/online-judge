from django.db import models

from judge.caching import cache_wrapper


class RecapEdition(models.Model):
    """One attempt at building an annual recap. Only ready builds can go live."""

    year = models.PositiveSmallIntegerField()
    cutoff_at = models.DateTimeField()  # Exclusive upper bound.
    created_at = models.DateTimeField(auto_now_add=True)
    is_ready = models.BooleanField(default=False)
    # Multiple NULLs are allowed. Only one edition may own /recap/ across all years.
    is_live = models.BooleanField(null=True, unique=True, default=None)
    community = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(is_live__isnull=True)
                | models.Q(is_live=True, is_ready=True),
                name="recap_live_requires_ready",
            )
        ]


class RecapSnapshot(models.Model):
    edition = models.ForeignKey(RecapEdition, on_delete=models.CASCADE)
    profile = models.ForeignKey("judge.Profile", on_delete=models.CASCADE)
    character_key = models.CharField(max_length=48)
    facts = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["edition", "profile"], name="recap_one_per_profile"
            )
        ]


@cache_wrapper(
    "recap_navigation", timeout=60, expected_type=bool, transaction_sensitive=True
)
def recap_available():
    """Only the navigation hint is cached. The page always reads the live marker."""
    return RecapEdition.objects.filter(is_live=True, is_ready=True, year=2026).exists()
