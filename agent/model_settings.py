"""Validated, host-owned settings; agent payloads cannot override them."""

import math

from django.utils.translation import gettext_lazy as _

from llm_service.config import CHATBOT_SUPPORTED_MODELS

REASONING_CHOICES = (
    ("", _("Model default")),
    ("low", _("Low")),
    ("medium", _("Medium")),
    ("high", _("High")),
)
CLAUDE_BUDGETS = {"low": 1024, "medium": 4096, "high": 6144}


def pi_models(*model_ids):
    """Host-controlled metadata, verified against Poe's catalog on 2026-10-10."""
    supported = {model["id"]: model for model in CHATBOT_SUPPORTED_MODELS}
    return [
        {
            "id": model_id,
            "name": model_id,
            "reasoning": False,
            "input": (
                ["text"]
                if model_id in ("glm-5.3", "hy4-preview")
                else ["text", "image"]
            ),
            "contextWindow": supported[model_id].get("context_tokens", 65536),
        }
        for model_id in dict.fromkeys(model_ids)
    ]


def validate_options(model, options):
    if not isinstance(options, dict) or set(options) - {
        "reasoning",
        "temperature",
        "max_tokens",
        "web_search",
    }:
        raise ValueError(_("Invalid model settings."))
    value = dict(options)
    # Legacy saved limits are deprecated; the provider chooses its output limit.
    value.pop("max_tokens", None)
    effort = value.get("reasoning", "")
    if effort not in ("", "low", "medium", "high"):
        raise ValueError(_("Choose a supported reasoning level."))
    if effort and not (model.lower().startswith("gpt-") or model.startswith("Claude-")):
        raise ValueError(
            _(
                "This model uses its default reasoning. Choose GPT or Claude to set a reasoning level."
            )
        )
    if "temperature" in value:
        temperature = value["temperature"]
        if (
            isinstance(temperature, bool)
            or not isinstance(temperature, (float, int))
            or not math.isfinite(temperature)
            or not 0 <= temperature <= 2
        ):
            raise ValueError(_("Temperature must be between 0 and 2."))
        if model.startswith("Claude-") and effort:
            raise ValueError(
                _("Leave temperature at its default when Claude reasoning is enabled.")
            )
    if "web_search" in value and not isinstance(value["web_search"], bool):
        raise ValueError(_("Invalid web search setting."))
    return value


def completion_options(model, options):
    options = validate_options(model, options)
    result = {}
    if "temperature" in options:
        result["temperature"] = options["temperature"]
    effort = options.get("reasoning")
    if effort:
        # Poe ignores the standard top-level reasoning_effort field.
        # Pass documented custom bot parameters via extra_body instead.
        result["extra_body"] = (
            {"thinking_budget": CLAUDE_BUDGETS[effort]}
            if model.startswith("Claude-")
            else {"reasoning_effort": effort}
        )
    return result
