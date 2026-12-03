import json
import logging
import re

from celery import shared_task
from celery.exceptions import Retry
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.utils.timezone import now
from django.utils.translation import gettext as _

from judge.models import ProfileModerationCase
from llm_service.config import get_config
from llm_service.llm_api import LLMService

logger = logging.getLogger(__name__)

PROFILE_MODERATION_RETRY_DELAYS = (60, 300, 900, 3600)


def queue_profile_moderation_case(
    case_id, delete_safe_case=False, trigger_user_id=None
):
    if not getattr(settings, "PROFILE_MODERATION_BATCH_ENABLED", True):
        return moderate_profile_case_task.delay(
            case_id, delete_safe_case=delete_safe_case, trigger_user_id=trigger_user_id
        )
    # The pending case itself is the durable queue. Beat collects it after commit.
    # Save caller-specific options only; registration needs no extra DB work.
    if delete_safe_case or trigger_user_id is not None:
        with transaction.atomic():
            case = (
                ProfileModerationCase.objects.select_for_update()
                .filter(
                    id=case_id,
                    status=ProfileModerationCase.STATUS_PENDING,
                    decision=ProfileModerationCase.DECISION_PENDING,
                )
                .first()
            )
            if case is not None:
                data = case.raw_response if isinstance(case.raw_response, dict) else {}
                state = data.get("batch", {})
                state = state if isinstance(state, dict) else {}
                if delete_safe_case:
                    state["delete_safe_case"] = True
                if trigger_user_id is not None:
                    state["trigger_user_id"] = trigger_user_id
                data["batch"] = state
                ProfileModerationCase.objects.filter(id=case.id).update(
                    raw_response=data, updated_at=now()
                )
    return {"queued": True, "case_id": case_id}


USERNAME_MODERATION_SYSTEM_PROMPT = """
You are a strict username moderation classifier for an educational programming site.
Classify usernames in any language, including Vietnamese.

Block usernames that are gambling/casino/betting spam, obscene, sexually explicit,
offensive, hateful, targeted harassment, impersonation, deceptive site-brand abuse,
or other harmful policy violations.

For gambling-related usernames, apply these rules strictly:
- BLOCK clear gambling promotion or spam patterns. This includes casino/betting
  keywords or Vietnamese gambling terms combined with digits, random-looking
  letters, promotional terms, or domain-like fragments such as "com" or "vip".
- Treat patterns such as "bet" plus digits/random characters, random characters
  plus "bet", "nhacai", "casino", "slot", "taixiu", "nohu", and obfuscated
  gambling-site or gambling-brand names as sufficient evidence to BLOCK. Do not
  require a profile, clickable link, or external proof of the account's intent.
- Examples that should normally be BLOCKED include: "bet921", "bet704544",
  "nrhrzbet", "kwinsacom", "nhacai123", "casino_vip", and "slot88".
- Do not block a normal name or ordinary word merely because it contains a short
  fragment such as "bet" or "win". For example, "Betty", "bettercoder",
  "alphabet", "beta_test", and "elizabeth" are safe unless other evidence makes
  them promotional or harmful.
- Use REVIEW only when the username is genuinely ambiguous between a plausible
  harmless meaning and a violation. Do not choose REVIEW merely because a clear
  gambling-spam pattern lacks additional context.

Jokes are allowed when they are not harmful, obscene, deceptive, or abusive.

Return exactly one JSON object with:
{
  "decision": "allow" | "review" | "block",
  "category": "safe" | "gambling" | "offensive" | "obscene" | "impersonation" | "spam" | "other",
  "confidence": 0.0-1.0,
  "reason": "short explanation"
}
""".strip()


PROFILE_ABOUT_MODERATION_SYSTEM_PROMPT = """
You are moderating a public self-description on an educational programming site.

Default to allow. Users may share normal personal introductions, real names,
school/class information, achievements, programming interests, GitHub/social
links, harmless jokes, and harmless self-promotion.

Flag only clearly unsafe public content:
- gambling, casino, betting, or adult-service spam
- phishing, malware, scam links, fake login/support links, or credential requests
- obscene or sexually explicit content
- hateful, threatening, or targeted harassment
- unrelated commercial spam or mass promotion
- harmful impersonation, such as claiming to be site admin/staff/support or
  speaking as the official site/team

BLOCK obvious gambling or commercial spam even when you cannot visit its links.
Visible evidence is sufficient when the self-description is mostly promotional
links, SEO/advertising text, calls to buy/register/contact, repeated unrelated
commercial links, or gambling-site/domain branding. Do not choose REVIEW merely
because you cannot externally verify a destination whose visible text is already
clearly promotional or gambling-related.

Use REVIEW for a bare or opaque link only when the visible text and domain provide
no clear harmful or promotional signal. A normal personal portfolio, GitHub,
school, social, or programming-project link is allowed.

Do not block normal personal information, school information, social links,
portfolio links, programming achievements, or ordinary self-expression.

Return exactly one JSON object with:
{
  "decision": "allow" | "review" | "block",
  "category": "safe" | "gambling" | "offensive" | "obscene" | "impersonation" | "spam" | "other",
  "confidence": 0.0-1.0,
  "reason": "short explanation"
}
""".strip()


def parse_profile_moderation_response(response):
    if not response:
        return None
    match = re.search(r"\{.*\}", response, flags=re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None

    decision = str(data.get("decision", "")).lower()
    category = str(data.get("category", "")).lower()
    if decision not in {
        ProfileModerationCase.DECISION_ALLOW,
        ProfileModerationCase.DECISION_REVIEW,
        ProfileModerationCase.DECISION_BLOCK,
    }:
        return None
    if category not in dict(ProfileModerationCase.CATEGORY_CHOICES):
        category = ProfileModerationCase.CATEGORY_OTHER

    try:
        confidence = float(data.get("confidence", 0))
    except (TypeError, ValueError):
        confidence = 0
    confidence = max(0, min(confidence, 1))

    return {
        "decision": decision,
        "category": category,
        "confidence": confidence,
        "reason": str(data.get("reason", ""))[:1000],
        "raw_response": data,
    }


parse_username_moderation_response = parse_profile_moderation_response


def get_profile_moderation_prompt(case):
    if case.target == ProfileModerationCase.TARGET_ABOUT:
        return (
            "Profile self-description to classify:\n%s" % case.display_value,
            PROFILE_ABOUT_MODERATION_SYSTEM_PROMPT,
        )
    return (
        "Username to classify:\n%s" % case.display_value,
        USERNAME_MODERATION_SYSTEM_PROMPT,
    )


def mark_stale_profile_moderation_case(case, reason):
    case.status = ProfileModerationCase.STATUS_REVIEWED
    case.decision = ProfileModerationCase.DECISION_ALLOW
    case.category = ProfileModerationCase.CATEGORY_SAFE
    case.reason = reason
    case.is_automated = True
    case.decided_at = now()
    case.save(
        update_fields=[
            "status",
            "decision",
            "category",
            "reason",
            "is_automated",
            "decided_at",
            "updated_at",
        ]
    )


def get_profile_moderation_skip_result(case):
    if case.status == ProfileModerationCase.STATUS_REVIEWED:
        return {"skipped": True, "reason": "already reviewed"}

    if (
        case.target == ProfileModerationCase.TARGET_USERNAME
        and case.user.username != case.username
    ):
        mark_stale_profile_moderation_case(
            case, _("Skipped because the username changed before moderation completed.")
        )
        return {"skipped": True, "reason": "stale username"}

    if case.target == ProfileModerationCase.TARGET_ABOUT and (
        case.user.profile.about or ""
    ) != (case.value_snapshot or ""):
        mark_stale_profile_moderation_case(
            case,
            _(
                "Skipped because the profile self-description changed before moderation completed."
            ),
        )
        return {"skipped": True, "reason": "stale profile self-description"}

    return None


def mark_profile_moderation_failure(case, reason, response=None):
    case.decision = ProfileModerationCase.DECISION_REVIEW
    case.category = ProfileModerationCase.CATEGORY_OTHER
    case.confidence = None
    case.reason = reason
    case.raw_response = {"response": response}
    case.is_automated = True
    case.save(
        update_fields=[
            "decision",
            "category",
            "confidence",
            "reason",
            "raw_response",
            "is_automated",
            "updated_at",
        ]
    )
    return {"error": reason, "decision": case.decision}


def retry_or_mark_profile_moderation_failure(task, case, response):
    retry_number = getattr(task.request, "retries", 0)
    if retry_number < len(PROFILE_MODERATION_RETRY_DELAYS):
        next_retry = retry_number + 1
        case.decision = ProfileModerationCase.DECISION_PENDING
        case.category = ProfileModerationCase.CATEGORY_OTHER
        case.confidence = None
        case.reason = "AI moderation unavailable; retry %d of %d scheduled." % (
            next_retry,
            len(PROFILE_MODERATION_RETRY_DELAYS),
        )
        case.raw_response = {"response": response}
        case.is_automated = True
        case.save(
            update_fields=[
                "decision",
                "category",
                "confidence",
                "reason",
                "raw_response",
                "is_automated",
                "updated_at",
            ]
        )
        raise task.retry(countdown=PROFILE_MODERATION_RETRY_DELAYS[retry_number])

    return mark_profile_moderation_failure(
        case,
        "AI moderation failed after retry attempts: no parseable response.",
        response=response,
    )


def _lock_profile_moderation_case(case_id, user_id):
    User.objects.select_for_update().get(pk=user_id)
    return (
        ProfileModerationCase.objects.select_for_update()
        .select_related("user", "user__profile")
        .get(pk=case_id)
    )


def _moderate_profile_case(task, case_id, delete_safe_case, trigger_user_id):
    user_id = ProfileModerationCase.objects.values_list("user_id", flat=True).get(
        pk=case_id
    )
    with transaction.atomic():
        case = _lock_profile_moderation_case(case_id, user_id)
        skip_result = get_profile_moderation_skip_result(case)
        if skip_result is not None:
            return skip_result

    submitted_at = case.updated_at
    prompt, system_prompt = get_profile_moderation_prompt(case)
    feature = (
        "profile_moderation"
        if case.target == ProfileModerationCase.TARGET_ABOUT
        else "username_moderation"
    )

    response = None
    failure_reason = None
    try:
        config = get_config()
        llm = LLMService(
            api_key=config.api_key,
            bot_name=config.get_bot_name_for_moderation(),
            sleep_time=config.sleep_time,
            timeout=min(config.timeout, 60),
            feature=feature,
            user_id=trigger_user_id,
            parameters=config.get_parameters_for_moderation(),
            metadata={
                "case_id": case.id,
                "target": case.target,
                "source": case.source,
                "target_user_id": case.user_id,
                "target_username": case.username,
            },
        )
        response = llm.call_llm(prompt, system_prompt=system_prompt)
        result = parse_profile_moderation_response(response)
    except Exception as exc:
        logger.exception("Profile moderation failed for case %s", case_id)
        failure_reason = "AI profile moderation failed: %s" % exc
        result = None

    with transaction.atomic():
        case = _lock_profile_moderation_case(case_id, user_id)
        skip_result = get_profile_moderation_skip_result(case)
        if skip_result is not None:
            return skip_result

        if case.updated_at != submitted_at:
            return {"skipped": True, "reason": "case changed during moderation"}

        if failure_reason is not None:
            return mark_profile_moderation_failure(case, failure_reason)

        if result is not None:
            return apply_profile_moderation_result(case, result, delete_safe_case)

        # Commit the retry state before propagating Celery's retry signal.
        try:
            return retry_or_mark_profile_moderation_failure(task, case, response)
        except Retry as exc:
            retry = exc
    raise retry


def apply_profile_moderation_result(case, result, delete_safe_case=False):
    case.decision = result["decision"]
    case.category = result["category"]
    case.confidence = result["confidence"]
    case.reason = result["reason"]
    case.raw_response = result["raw_response"]
    case.is_automated = True

    if result["decision"] == ProfileModerationCase.DECISION_BLOCK:
        case.disable_user()
    elif result["decision"] == ProfileModerationCase.DECISION_ALLOW:
        if (
            delete_safe_case
            and case.source == ProfileModerationCase.SOURCE_AUDIT
            and not case.public_identity_hidden
            and case.moderator_id is None
        ):
            case.delete()
            return {
                "decision": result["decision"],
                "category": result["category"],
                "confidence": result["confidence"],
                "status": "deleted",
            }
        case.allow()
    else:
        case.status = ProfileModerationCase.STATUS_PENDING
        case.save(
            update_fields=[
                "decision",
                "category",
                "confidence",
                "reason",
                "raw_response",
                "is_automated",
                "updated_at",
            ]
        )

    return {
        "decision": case.decision,
        "category": case.category,
        "confidence": case.confidence,
        "status": case.status,
    }


@shared_task(bind=True, max_retries=len(PROFILE_MODERATION_RETRY_DELAYS))
def moderate_profile_case_task(
    self, case_id, delete_safe_case=False, trigger_user_id=None
):
    if getattr(settings, "PROFILE_MODERATION_BATCH_ENABLED", True):
        return queue_profile_moderation_case(case_id, delete_safe_case, trigger_user_id)
    return _moderate_profile_case(
        self,
        case_id,
        delete_safe_case=delete_safe_case,
        trigger_user_id=trigger_user_id,
    )


@shared_task(bind=True, max_retries=len(PROFILE_MODERATION_RETRY_DELAYS))
def moderate_username_task(self, case_id, delete_safe_case=False, trigger_user_id=None):
    if getattr(settings, "PROFILE_MODERATION_BATCH_ENABLED", True):
        return queue_profile_moderation_case(case_id, delete_safe_case, trigger_user_id)
    return _moderate_profile_case(
        self,
        case_id,
        delete_safe_case=delete_safe_case,
        trigger_user_id=trigger_user_id,
    )
