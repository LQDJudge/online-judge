import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class AgentGoal(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    organization = models.ForeignKey(
        "judge.Organization", null=True, blank=True, on_delete=models.PROTECT
    )
    title = models.CharField(_("Title"), max_length=150)
    prompt = models.TextField(_("Goal"))
    is_chat = models.BooleanField(_("Chat thread"), default=False, db_index=True)
    model = models.CharField(_("Model"), max_length=100, default="Gemini-3-Flash")
    review_model = models.CharField(
        _("Review model"), max_length=100, default="Claude-Sonnet-4.6"
    )
    model_settings = models.JSONField(default=dict, blank=True)
    review_settings = models.JSONField(default=dict, blank=True)
    target_count = models.PositiveIntegerField(
        _("Target draft count"),
        default=0,
        help_text=_("Use 0 to keep a daily goal running indefinitely."),
    )
    target_kind = models.CharField(
        _("Target draft type"),
        max_length=12,
        default="problem",
        choices=(
            ("problem", _("Problem")),
            ("contest", _("Contest")),
            ("post", _("Post")),
        ),
    )
    state = models.CharField(
        max_length=16,
        default="active",
        choices=(
            ("active", _("Active")),
            ("paused", _("Paused")),
            ("complete", _("Complete")),
            ("deleted", _("Deleted")),
        ),
    )
    daily = models.BooleanField(_("Run daily"), default=False)
    timezone_name = models.CharField(
        _("Timezone"), max_length=64, default="Asia/Ho_Chi_Minh"
    )
    daily_time = models.TimeField(_("Daily time"), default="04:00")
    next_run_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.title


class AgentRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    goal = models.ForeignKey(AgentGoal, related_name="runs", on_delete=models.PROTECT)
    status = models.CharField(
        max_length=16,
        default="queued",
        db_index=True,
        choices=(
            ("queued", _("Queued")),
            ("running", _("Running")),
            ("succeeded", _("Succeeded")),
            ("failed", _("Failed")),
            ("cancelled", _("Cancelled")),
            ("timed_out", _("Timed out")),
        ),
    )
    prompt = models.TextField()
    model = models.CharField(max_length=100)
    review_model = models.CharField(max_length=100)
    model_settings = models.JSONField(default=dict)
    review_settings = models.JSONField(default=dict)
    organization_id_snapshot = models.PositiveIntegerField(null=True)
    purpose = models.CharField(max_length=20, default="authoring")
    token_digest = models.CharField(max_length=64, blank=True)
    cancel_requested = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    expires_at = models.DateTimeField(null=True, db_index=True)
    result = models.JSONField(default=dict)
    stream = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    request_count = models.PositiveIntegerField(default=0)
    tool_count = models.PositiveIntegerField(default=0)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    usage_complete = models.BooleanField(default=True)


class AgentEvent(models.Model):
    run = models.ForeignKey(AgentRun, related_name="events", on_delete=models.CASCADE)
    kind = models.CharField(max_length=30)
    content = models.TextField()
    message_key = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


class AgentDraft(models.Model):
    goal = models.ForeignKey(AgentGoal, related_name="drafts", on_delete=models.PROTECT)
    run = models.ForeignKey(AgentRun, on_delete=models.PROTECT)
    kind = models.CharField(max_length=12)
    object_id = models.PositiveIntegerField()
    key = models.CharField(max_length=100)
    site_hash = models.CharField(max_length=64, blank=True)
    revision = models.CharField(max_length=64, blank=True)
    package = models.JSONField(default=dict)
    ready_revision = models.CharField(max_length=64, blank=True)
    accepted_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["kind", "object_id"], name="agent_unique_draft_object"
            ),
            models.UniqueConstraint(
                fields=["goal", "kind", "key"], name="agent_unique_goal_key"
            ),
        ]


class AgentExecution(models.Model):
    draft = models.ForeignKey(
        AgentDraft, related_name="executions", on_delete=models.PROTECT
    )
    run = models.ForeignKey(AgentRun, on_delete=models.PROTECT)
    submission = models.OneToOneField(
        "judge.Submission", null=True, on_delete=models.PROTECT
    )
    validation = models.OneToOneField(
        "judge.ProblemValidation", null=True, on_delete=models.PROTECT
    )
    review = models.ForeignKey(
        "judge.ProblemReviewRun", null=True, on_delete=models.PROTECT
    )
    revision = models.CharField(max_length=64)
    role = models.CharField(max_length=30)
    evidence = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class AgentToolCall(models.Model):
    run = models.ForeignKey(AgentRun, on_delete=models.CASCADE)
    request_id = models.CharField(max_length=80)
    name = models.CharField(max_length=60)
    arguments_hash = models.CharField(max_length=64)
    result = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["run", "request_id"], name="agent_unique_tool_request"
            )
        ]


class AgentCoordinator(models.Model):
    """One row serializes claiming and scheduling across Celery workers."""

    name = models.CharField(max_length=20, primary_key=True)


class AgentAttachment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    goal = models.ForeignKey(
        AgentGoal, related_name="attachments", on_delete=models.PROTECT
    )
    run = models.ForeignKey(
        AgentRun, related_name="attachments", null=True, on_delete=models.SET_NULL
    )
    name = models.CharField(max_length=255)
    kind = models.CharField(max_length=10)
    mime_type = models.CharField(max_length=50)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    my_file = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["expired_at", "created_at"], name="agent_attachment_expiry_idx"
            )
        ]
