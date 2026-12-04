from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db.models import F, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.encoding import smart_str
from django.views.generic.list import BaseListView

from chat_box.models import Room, UserRoom
from chat_box.utils import encrypt_url

from judge.jinja2.gravatar import gravatar
from judge.models import (
    Contest,
    Organization,
    Problem,
    Profile,
    Quiz,
    QuizQuestion,
    CourseLesson,
)
from judge.utils.quiz_question_search import (
    choice_text_search,
    question_bank_visible_questions,
)


def _parse_question_id_search(term):
    normalized = term.strip()
    if normalized.startswith("#"):
        normalized = normalized[1:]
    if normalized[:1].lower() == "q":
        normalized = normalized[1:]
    if normalized.isdigit():
        return int(normalized)
    return None


def _get_user_queryset(term, org_id=None, user=None):
    if org_id:
        try:
            org = Organization.objects.get(id=org_id)
        except Exception:
            raise Http404()
        if org.has_school() and (user is None or not org.school_accessible_by(user)):
            raise PermissionDenied
        qs = org.members.all()
    else:
        qs = Profile.objects
    if term.endswith(" "):
        qs = qs.filter(user__username=term.strip())
    else:
        qs = qs.filter(user__username__icontains=term)
    return qs


class Select2View(BaseListView):
    paginate_by = 20

    def get(self, request, *args, **kwargs):
        self.request = request
        self.term = kwargs.get("term", request.GET.get("term", ""))
        self.object_list = self.get_queryset()
        context = self.get_context_data()

        return JsonResponse(
            {
                "results": [
                    {
                        "text": smart_str(self.get_name(obj)),
                        "id": obj.pk,
                    }
                    for obj in context["object_list"]
                ],
                "more": context["page_obj"].has_next(),
            }
        )

    def get_name(self, obj):
        return str(obj)


class UserSelect2View(Select2View):
    def get(self, request, *args, **kwargs):
        self.org_id = kwargs.get("org_id", request.GET.get("org_id", ""))
        return super(UserSelect2View, self).get(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _get_user_queryset(self.term, self.org_id, self.request.user)
            .annotate(username=F("user__username"))
            .only("id")
            .order_by("id")
        )

    def get_name(self, obj):
        return obj.username


class OrganizationSelect2View(Select2View):
    def get_queryset(self):
        queryset = Organization.objects.filter(name__icontains=self.term)

        if self.request.user.is_superuser:
            return queryset

        # For regular users, only show organizations they are admin of
        if self.request.user.is_authenticated:
            profile = self.request.user.profile
            # Show only organizations where user is an admin
            admin_org_ids = profile.get_admin_organization_ids()
            queryset = queryset.filter(id__in=admin_org_ids)
        else:
            # Anonymous users should see no organizations
            queryset = queryset.none()

        return queryset


class ProblemSelect2View(Select2View):
    def get_queryset(self):
        return (
            Problem.get_visible_problems(self.request.user)
            .filter(Q(code__icontains=self.term) | Q(name__icontains=self.term))
            .distinct()
        )


class ContestSelect2View(Select2View):
    def get(self, request, *args, **kwargs):
        self.problem_id = kwargs.get("problem_id", request.GET.get("problem_id", ""))
        return super(ContestSelect2View, self).get(request, *args, **kwargs)

    def get_queryset(self):
        q = Contest.get_visible_contests(self.request.user).filter(
            Q(key__icontains=self.term) | Q(name__icontains=self.term)
        )
        if self.problem_id:
            q = q.filter(problems=self.problem_id)
        return q


def user_search_result(profile, gravatar_size=32):
    return {
        "text": profile.username,
        "id": profile.pk,
        "gravatar_url": gravatar(profile, gravatar_size),
        "display_rank": profile.get_display_rank(),
    }


class UserSearchSelect2View(BaseListView):
    paginate_by = 20

    def get_queryset(self):
        return _get_user_queryset(self.term)

    def get_json_result_from_object(self, pk):
        return user_search_result(Profile(id=pk), self.gravatar_size)

    def get(self, request, *args, **kwargs):
        self.request = request
        self.kwargs = kwargs
        self.term = kwargs.get("term", request.GET.get("term", ""))
        self.gravatar_size = request.GET.get("gravatar_size", 32)

        self.object_list = self.get_queryset().values_list("pk", flat=True)

        context = self.get_context_data()

        return JsonResponse(
            {
                "results": [
                    self.get_json_result_from_object(pk)
                    for pk in context["object_list"]
                ],
                "more": context["page_obj"].has_next(),
            }
        )

    def get_name(self, obj):
        return str(obj)


class ContestUserSearchSelect2View(UserSearchSelect2View):
    def get_queryset(self):
        contest = get_object_or_404(Contest, key=self.kwargs["contest"])
        if not contest.is_accessible_by(
            self.request.user
        ) or not contest.can_see_full_scoreboard(self.request.user):
            raise Http404()

        return Profile.objects.filter(
            contest_history__contest=contest, user__username__icontains=self.term
        ).distinct()


class TicketUserSelect2View(UserSearchSelect2View):
    def get_queryset(self):
        return Profile.objects.filter(
            tickets__isnull=False, user__username__icontains=self.term
        ).distinct()

    def get_json_result_from_object(self, pk):
        profile = Profile.objects.select_related("user").get(id=pk)
        return {
            "text": profile.username,
            "id": profile.username,  # Use username as ID instead of pk for filtering
            "gravatar_url": gravatar(
                pk,
                self.gravatar_size,
            ),
            "display_rank": profile.get_display_rank(),
        }


class AssigneeSelect2View(UserSearchSelect2View):
    def get_queryset(self):
        return Profile.objects.filter(
            assigned_tickets__isnull=False, user__username__icontains=self.term
        ).distinct()

    def get_json_result_from_object(self, pk):
        profile = Profile.objects.select_related("user").get(id=pk)
        return {
            "text": profile.username,
            "id": profile.username,  # Use username as ID instead of pk for filtering
            "gravatar_url": gravatar(
                pk,
                self.gravatar_size,
            ),
            "display_rank": profile.get_display_rank(),
        }


class ChatUserSearchSelect2View(UserSearchSelect2View):
    result_limit_per_kind = 10

    def get_json_result_from_object(self, pk):
        if not self.request.user.is_authenticated:
            raise Http404()
        profile = Profile(id=pk)
        return {
            "text": profile.username,
            "id": encrypt_url(self.request.profile.id, pk),
            "kind": "user",
            "gravatar_url": gravatar(
                pk,
                self.gravatar_size,
            ),
            "display_rank": profile.get_display_rank(),
        }

    def get(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            raise Http404()
        self.request = request
        self.term = kwargs.get("term", request.GET.get("term", "")).strip()[:100]
        self.gravatar_size = request.GET.get("gravatar_size", 32)
        if not self.term:
            return JsonResponse({"results": [], "more": False})

        user_ids = list(
            self.get_queryset()
            .order_by("user__username")
            .values_list("pk", flat=True)[: self.result_limit_per_kind + 1]
        )
        room_rows = list(
            UserRoom.objects.filter(
                user=request.profile,
                state=UserRoom.State.ACTIVE,
                room__room_type__in=[Room.Type.GROUP, Room.Type.CHANNEL],
                room__name__icontains=self.term,
            )
            .order_by("-room__last_activity_at", "-room_id")
            .values(
                "room_id",
                "room__name",
                "room__room_type",
                "room__channel_kind",
                "room__avatar",
            )[: self.result_limit_per_kind + 1]
        )
        more = (
            len(user_ids) > self.result_limit_per_kind
            or len(room_rows) > self.result_limit_per_kind
        )
        visible_user_ids = user_ids[: self.result_limit_per_kind]
        visible_room_ids = [
            room["room_id"] for room in room_rows[: self.result_limit_per_kind]
        ]
        # Both serializers below use CacheableModel properties. Warm each model
        # once so typeahead remains a fixed-query endpoint on a cold cache.
        Profile.get_cached_instances(*visible_user_ids)
        cached_rooms = {
            room.id: room for room in Room.get_cached_instances(*visible_room_ids)
        }
        room_results = [
            {
                "text": room["room__name"],
                "id": "room:%s" % room["room_id"],
                "kind": "room",
                "room_type": room["room__room_type"],
                "channel_kind": room["room__channel_kind"],
                "avatar_url": cached_rooms[room["room_id"]].get_avatar_url(),
                "url": reverse("chat", args=[room["room_id"]]),
            }
            for room in room_rows[: self.result_limit_per_kind]
            if room["room_id"] in cached_rooms
        ]
        user_results = [self.get_json_result_from_object(pk) for pk in visible_user_ids]
        return JsonResponse(
            {
                "results": room_results + user_results,
                "more": more,
            }
        )


class ProblemAuthorSearchSelect2View(UserSearchSelect2View):
    def get_queryset(self):
        return Profile.objects.filter(
            authored_problems__isnull=False, user__username__icontains=self.term
        ).distinct()

    def get_json_result_from_object(self, pk):
        return {
            "text": Profile(pk).username,
            "id": pk,
        }


class QuizUserSearchSelect2View(UserSearchSelect2View):
    def get_queryset(self):
        quiz = get_object_or_404(Quiz, code=self.kwargs["quiz"])
        # Check if user can edit this quiz
        if not quiz.can_manage_attempts_by(self.request.user):
            raise Http404()

        return Profile.objects.filter(
            quiz_attempts__quiz=quiz, user__username__icontains=self.term
        ).distinct()


class QuizSelect2View(Select2View):
    def get_queryset(self):
        queryset = Quiz.objects.filter(
            Q(code__icontains=self.term) | Q(title__icontains=self.term)
        )

        # Filter by permissions if user is not superuser
        if self.request.user.is_authenticated and not self.request.user.is_superuser:
            profile = self.request.user.profile
            queryset = queryset.filter(
                Q(is_public=True)
                | Q(authors__id=profile.id)
                | Q(curators__id=profile.id)
            ).distinct()
        elif not self.request.user.is_authenticated:
            queryset = queryset.none()

        return queryset

    def get_name(self, obj):
        return f"{obj.code} - {obj.title}"


class QuizQuestionAuthorSelect2View(Select2View):
    def get_queryset(self):
        if not self.request.user.is_authenticated:
            raise PermissionDenied

        term = self.term.strip()
        if not term:
            return User.objects.none()

        visible_questions = question_bank_visible_questions(self.request)
        return (
            User.objects.filter(
                username__icontains=term,
                profile__authored_quiz_questions__in=visible_questions,
            )
            .only("username")
            .order_by("username")
            .distinct()
        )


class QuizQuestionSelect2View(Select2View):
    def get_queryset(self):
        question_id = _parse_question_id_search(self.term)
        question_filter = (
            Q(title__icontains=self.term)
            | Q(content__icontains=self.term)
            | choice_text_search(self.term)
        )
        if question_id is not None:
            question_filter |= Q(id=question_id)

        queryset = QuizQuestion.objects.filter(question_filter)

        # Filter by permissions if user is not superuser
        if self.request.user.is_authenticated:
            if not self.request.user.is_superuser:
                profile = self.request.user.profile
                # Show public questions or questions user can edit
                queryset = queryset.filter(
                    Q(is_public=True)
                    | Q(authors__id=profile.id)
                    | Q(curators__id=profile.id)
                ).distinct()
        else:
            # Anonymous users only see public questions
            queryset = queryset.filter(is_public=True)

        return queryset

    def get(self, request, *args, **kwargs):
        self.request = request
        self.term = kwargs.get("term", request.GET.get("term", ""))
        self.object_list = self.get_queryset()
        context = self.get_context_data()

        return JsonResponse(
            {
                "results": [
                    {
                        "text": smart_str(self.get_name(obj)),
                        "id": obj.pk,
                        "type": obj.get_question_type_display(),
                        "type_code": obj.question_type,
                    }
                    for obj in context["object_list"]
                ],
                "more": context["page_obj"].has_next(),
            }
        )

    def get_name(self, obj):
        return f"Q{obj.pk}: {obj.title}"


class CourseLessonSelect2View(Select2View):
    def get_queryset(self):
        queryset = CourseLesson.objects.filter(title__icontains=self.term)

        # Filter by course access
        if self.request.user.is_authenticated and not self.request.user.is_superuser:
            from judge.models import Course

            profile = self.request.user.profile
            # Get courses the user can access
            accessible_courses = Course.objects.filter(
                Q(is_public=True)
                | Q(organizations__in=profile.organizations.all())
                | Q(course_roles__user=profile)
            ).distinct()
            queryset = queryset.filter(course__in=accessible_courses)
        elif not self.request.user.is_authenticated:
            queryset = queryset.none()

        return queryset.select_related("course")

    def get_name(self, obj):
        return f"{obj.course.name} - {obj.title}"
