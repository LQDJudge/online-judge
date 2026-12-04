from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Count, Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.translation import gettext as _
from django.views.generic import ListView, View

from judge.models import Notification
from judge.models.notification import NotificationCategory, unseen_notifications_count
from judge.utils.infinite_paginator import InfinitePaginationMixin
from judge.utils.views import paginate_query_context

__all__ = ["NotificationList", "NotificationMarkAsRead"]


class NotificationList(LoginRequiredMixin, InfinitePaginationMixin, ListView):
    model = Notification
    context_object_name = "notifications"
    template_name = "notification/list.html"
    paginate_by = 50

    @cached_property
    def filters(self):
        filters = {
            field: self.request.GET.get(field, "").strip()
            for field in ("category", "status", "author", "search")
        }
        if filters["status"] not in ("read", "unread"):
            filters["status"] = ""
        return filters

    def get_queryset(self):
        status = self.filters["status"]
        queryset = Notification.objects.get_filtered_notifications(
            owner=self.request.profile,
            category=self.filters["category"],
            is_read=status == "read" if status else None,
            search=self.filters["search"],
        )
        if self.filters["author"]:
            queryset = queryset.filter(author__user__username=self.filters["author"])
        return queryset.order_by("-time", "-id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["unseen_count"] = unseen_notifications_count(self.request.profile)
        context["title"] = _("Notifications (%d unseen)") % context["unseen_count"]
        context.update(
            paginate_query_context(self.request, path=reverse("notification"))
        )
        context.update(
            {f"current_{field}": term for field, term in self.filters.items()}
        )
        context["page_has_unread"] = any(
            not notification.is_read for notification in context["notifications"]
        )

        # Compute all category and page-level statistics in one grouped query.
        # Categories with no notifications are filled with zero below so the
        # filter remains complete. Python's stable sort preserves the existing
        # category order when unseen counts are tied.
        category_stats = {
            row["category"]: row
            for row in Notification.objects.filter(owner=self.request.profile)
            .values("category")
            .annotate(
                total=Count("id"),
                unseen=Count("id", filter=Q(is_read=False)),
            )
        }
        notification_categories = [
            (value, label, category_stats.get(value, {}).get("unseen", 0))
            for value, label in NotificationCategory.choices
        ]
        notification_categories.sort(key=lambda item: -item[2])

        context["notification_categories"] = notification_categories
        context["total_notifications"] = sum(
            row["total"] for row in category_stats.values()
        )
        context["unread_notifications"] = sum(
            row["unseen"] for row in category_stats.values()
        )

        return context


class NotificationMarkAsRead(View):
    """Mark selected notifications or the signed-in user's entire inbox as read."""

    def post(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "Authentication required"}, status=401)

        notification_ids = request.POST.getlist("notification_ids[]")
        scope = request.POST.get("scope", "selected")
        if scope not in ("selected", "all") or (scope == "all" and notification_ids):
            return JsonResponse({"error": "Invalid notification scope"}, status=400)
        if scope == "selected" and not notification_ids:
            return JsonResponse({"error": "No notification IDs provided"}, status=400)

        try:
            count = Notification.objects.mark_as_read(
                user=request.profile,
                notification_ids=None if scope == "all" else notification_ids,
            )
            return JsonResponse(
                {
                    "success": True,
                    "marked_count": count,
                    "new_unread_count": unseen_notifications_count(request.profile),
                }
            )
        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)
