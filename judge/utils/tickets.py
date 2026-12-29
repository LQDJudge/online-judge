from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from judge.models import Problem, Ticket
from judge.models.contest import get_contest_problem_ids
from judge.models.notification import Notification, NotificationCategory
from judge.utils.problems import editable_problems


def own_ticket_filter(profile_id):
    return Q(assignees__id=profile_id) | Q(user_id=profile_id)


def filter_visible_tickets(queryset, user, profile=None):
    if profile is None:
        profile = user.profile
    return queryset.filter(
        own_ticket_filter(profile.id)
        | Q(
            content_type=ContentType.objects.get_for_model(Problem),
            object_id__in=editable_problems(user, profile),
        )
    ).distinct()


def participant_tickets(participation):
    # Tickets link to a problem, which can also be used in an earlier contest.
    return Ticket.objects.filter(
        user_id=participation.user_id,
        content_type=ContentType.objects.get_for_model(Problem),
        object_id__in=get_contest_problem_ids(participation.contest_id),
        time__gte=participation.real_start,
    )


def unread_ticket_replies(participation):
    """Return only identifiers. Fetch private message text when opening the inbox."""
    notifications = (
        Notification.objects.filter(
            owner_id=participation.user_id,
            category=NotificationCategory.TICKET,
            is_read=False,
            time__gte=participation.real_start,
        )
        .order_by("-pk")
        .values_list("id", "extra_data")
    )
    replies = [
        {"id": pk, "ticket": data["ticket_id"], "message": data["message_id"]}
        for pk, data in notifications
        if data.get("message_id") and data.get("ticket_id")
    ]
    if not replies:
        return []
    problems = dict(
        participant_tickets(participation)
        .filter(pk__in={r["ticket"] for r in replies})
        .values_list("pk", "object_id")
    )
    return [
        dict(reply, problem=problems[reply["ticket"]])
        for reply in replies
        if reply["ticket"] in problems
    ]
