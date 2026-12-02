from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.conf import settings
from django.utils.translation import gettext_lazy as _

from agent.model_settings import REASONING_CHOICES, validate_options
from agent.models import AgentGoal
from llm_service.config import CHATBOT_SUPPORTED_MODELS


class ModelSettingsMixin(forms.ModelForm):
    reasoning = forms.ChoiceField(
        label=_("Reasoning"),
        choices=REASONING_CHOICES,
        required=False,
        help_text=_(
            "GPT and Claude support low, medium and high reasoning. Other models use their provider default."
        ),
    )
    review_reasoning = forms.ChoiceField(
        label=_("Review reasoning"), choices=REASONING_CHOICES, required=False
    )
    web_search = forms.BooleanField(
        label=_("Allow web search"),
        required=False,
        help_text=_(
            "Allows the agent to research the web using GPT-5.4. Searches use additional model requests."
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if kwargs.get("instance") is None:
            for field, setting in (
                ("model", "AGENT_DEFAULT_MODEL"),
                ("review_model", "AGENT_DEFAULT_REVIEW_MODEL"),
            ):
                if hasattr(settings, setting) and field not in (
                    kwargs.get("initial") or {}
                ):
                    self.initial[field] = getattr(settings, setting)
        options = self.instance.model_settings or {}
        for name in ("reasoning", "web_search"):
            if name in options:
                self.initial[name] = options[name]
        self.initial["review_reasoning"] = (self.instance.review_settings or {}).get(
            "reasoning", ""
        )

    def clean(self):
        cleaned = super().clean()
        for model_field, reasoning_field, destination in (
            ("model", "reasoning", "model_settings"),
            ("review_model", "review_reasoning", "review_settings"),
        ):
            if model_field not in cleaned:
                continue
            options = {"reasoning": cleaned.get(reasoning_field) or ""}
            if destination == "model_settings":
                options["web_search"] = bool(cleaned.get("web_search"))
            try:
                setattr(
                    self.instance,
                    destination,
                    validate_options(cleaned[model_field], options),
                )
            except ValueError as exc:
                self.add_error(reasoning_field, str(exc))
        if cleaned.get("model") == cleaned.get("review_model") and cleaned.get(
            "reasoning", ""
        ) != cleaned.get("review_reasoning", ""):
            self.add_error(
                "review_reasoning",
                _(
                    "Use the same reasoning level when author and review use the same model."
                ),
            )
        return cleaned


class GoalForm(ModelSettingsMixin):
    model = forms.ChoiceField(
        label=_("Model"),
        choices=[
            (m["id"], m["name"])
            for m in CHATBOT_SUPPORTED_MODELS
            if m.get("supports_tools", True)
        ],
    )
    review_model = forms.ChoiceField(
        label=_("Review model"),
        choices=[
            (m["id"], m["name"])
            for m in CHATBOT_SUPPORTED_MODELS
            if m.get("supports_tools", True)
        ],
    )

    class Meta:
        model = AgentGoal
        fields = (
            "title",
            "prompt",
            "model",
            "review_model",
            "target_count",
            "target_kind",
            "daily",
            "timezone_name",
            "daily_time",
        )
        widgets = {
            "prompt": forms.Textarea(attrs={"rows": 6}),
            "daily_time": forms.TimeInput(attrs={"type": "time"}),
        }

    def clean_timezone_name(self):
        value = self.cleaned_data["timezone_name"]
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise forms.ValidationError(_("Choose a valid IANA timezone."))
        return value

    def clean_prompt(self):
        value = self.cleaned_data["prompt"].strip()
        if not value or len(value) > 20000:
            raise forms.ValidationError(
                _("The goal must contain between 1 and 20000 characters.")
            )
        return value


class ThreadSettingsForm(ModelSettingsMixin):
    model = GoalForm.base_fields["model"]
    review_model = GoalForm.base_fields["review_model"]

    class Meta:
        model = AgentGoal
        fields = ("title", "model", "review_model")


class NewThreadForm(ThreadSettingsForm):
    use_required_attribute = False
    title = forms.CharField(label=_("Title"), max_length=150, required=False)
    message = forms.CharField(
        label=_("Message"),
        max_length=20000,
        widget=forms.Textarea(
            attrs={"rows": 1, "placeholder": _("Message the agent…")}
        ),
    )


class JudgingBudgetApprovalForm(forms.Form):
    code = forms.RegexField(
        label=_("Problem code"), regex=r"^[a-z][a-z0-9]{2,19}$", max_length=20
    )
    time_limit = forms.FloatField(
        label=_("Time limit per test (seconds)"),
        min_value=settings.DMOJ_PROBLEM_MIN_TIME_LIMIT,
        max_value=settings.DMOJ_PROBLEM_MAX_TIME_LIMIT,
    )
    case_count = forms.IntegerField(
        label=_("Number of test cases"), min_value=1, max_value=200
    )
    reason = forms.CharField(
        label=_("Reason for the higher judging budget"),
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
