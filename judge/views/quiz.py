import csv
import json
import logging
from collections import Counter, defaultdict

from django import forms
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.views import redirect_to_login
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Avg, Count, Exists, F, Max, OuterRef, Q, StdDev
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import reverse, reverse_lazy
from django.utils.http import urlencode
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext as _, gettext_lazy
from django.views.generic import (
    ListView,
    View,
    DetailView,
    CreateView,
    UpdateView,
    DeleteView,
)
from django.views.generic.detail import SingleObjectMixin

from reversion import revisions
from reversion.models import Version

from ai_features.quiz_ai_service import has_question_text
from judge.tasks.llm import (
    improve_question_markdown_task,
    generate_question_explanation_task,
)
from judge.forms import AuthorManagedRoleFieldsMixin
from judge.utils.permissions import can_use_ai_features

from judge.widgets import HeavySelect2MultipleWidget, HeavyPreviewPageDownWidget

from judge.models import (
    Contest,
    ContestParticipation,
    ContestProblem,
    Quiz,
    QuizQuestion,
    QuizQuestionAssignment,
    QuizAttempt,
    QuizAnswer,
    QuizAnswerFile,
    CourseLessonQuiz,
    CourseLesson,
    Profile,
)
from judge.models.quiz import MAX_QUESTION_POINTS, QuizQuestionType
from judge.models.course import Course
from judge.utils.views import (
    DiggPaginatorMixin,
    QueryStringSortMixin,
    TitleMixin,
    paginate_query_context,
)
from judge.utils.history import RevisionDiffMixin
from judge.utils.course_prerequisites import require_lesson_access
from judge.utils.quiz_attempts import (
    finalize_locked_attempt,
    serialize_multiple_true_false_answer as _serialize_multiple_true_false_answer,
)
from judge.utils.quiz_grading import (
    apply_manual_answer_points,
    sync_contest_quiz_result,
    validate_manual_answer_points,
)
from judge.utils.quiz_question_validation import (
    configure_question_content_field,
    validate_question_data,
)
from judge.utils.quiz_question_search import (
    choice_text_search,
    question_bank_visible_questions,
)

# =============================================================================
# Permission Mixins
# =============================================================================


class QuizEditorMixin(UserPassesTestMixin):
    """Mixin that checks if user can create/manage quizzes.

    Permission is granted to any authenticated user.
    Object-level editing is protected by QuizObjectEditorMixin.
    """

    def test_func(self):
        return self.request.user.is_authenticated

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            raise PermissionDenied(_("You do not have permission to manage quizzes."))
        return super().handle_no_permission()  # anonymous -> redirect to login


class QuestionAccessMixin(UserPassesTestMixin):
    """Mixin that checks if user can view a specific question.

    Access is granted if:
    - Question is public
    - User is an author or curator of the question
    - User is superuser
    """

    def test_func(self):
        if not self.request.user.is_authenticated:
            return False
        question = self.get_object()
        # Public questions are accessible by all authenticated users
        if question.is_public:
            return True
        if self.request.user.is_superuser:
            return True
        # Check if user is author or curator
        return question.is_editor(self.request.user.profile)

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            raise Http404()  # hide existence from authenticated non-editors
        return super().handle_no_permission()  # anonymous -> redirect to login


class QuestionEditorMixin(UserPassesTestMixin):
    """Mixin that checks if user can edit a specific question."""

    def test_func(self):
        if not self.request.user.is_authenticated:
            return False
        if self.request.user.is_superuser:
            return True
        # Get the question object
        question = self.get_object()
        return question.is_editable_by(self.request.user)

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            raise PermissionDenied(
                _("You do not have permission to edit this question.")
            )
        return super().handle_no_permission()  # anonymous -> redirect to login


def _get_short_answer_accepted_answers(correct_answers):
    if not isinstance(correct_answers, dict):
        return []
    answers = correct_answers.get("answers") or []
    if isinstance(answers, str):
        answers = [answers]
    if not isinstance(answers, list):
        return []
    return [
        str(answer).strip()
        for answer in answers
        if answer is not None and str(answer).strip()
    ]


def _parse_question_id_search(search):
    normalized = search.strip()
    if normalized.startswith("#"):
        normalized = normalized[1:]
    if normalized[:1].lower() == "q":
        normalized = normalized[1:]
    if normalized.isdigit():
        return int(normalized)
    return None


class QuizObjectEditorMixin(UserPassesTestMixin):
    """Mixin that checks if user can edit a specific quiz."""

    def test_func(self):
        if not self.request.user.is_authenticated:
            return False
        if self.request.user.is_superuser:
            return True
        quiz = self.get_object()
        if self.request.resolver_match and self.request.resolver_match.url_name in {
            "quiz_statistics",
            "quiz_export_csv",
            "quiz_question_analysis",
            "quiz_grade_tab",
            "quiz_regrade",
        }:
            return quiz.can_manage_attempts_by(self.request.user)
        return quiz.is_editable_by(self.request.user)

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            raise PermissionDenied(_("You do not have permission to edit this quiz."))
        return super().handle_no_permission()  # anonymous -> redirect to login


class PendingGradingCountMixin:
    """Mixin to add pending grading count to context for the sidebar badge.

    In contest mode: Shows only pending grading from quizzes in the current contest.
    """

    @property
    def _in_contest(self):
        """Check if user is currently in a contest"""
        return (
            self.request.user.is_authenticated
            and self.request.profile.current_contest is not None
            and self.request.in_contest
        )

    def get_pending_grading_count(self):
        """Get count of attempts that need grading."""
        if not self.request.user.is_authenticated:
            return 0

        pending_base = QuizAttempt.objects.filter(
            is_submitted=True,
            answers__question__question_type="ES",
            answers__graded_at__isnull=True,
        )

        # In contest mode, filter to attempts taken during this contest
        if self._in_contest:
            participation = self.request.profile.current_contest
            # Filter by contest_participation to only count attempts taken during this contest
            pending_base = pending_base.filter(
                contest_participation__contest=participation.contest
            )

            # Still apply permission checks: only count for quizzes user can edit
            if not self.request.user.is_superuser:
                profile = getattr(self.request, "profile", None)
                if profile:
                    pending_base = pending_base.filter(
                        Q(quiz__authors=profile) | Q(quiz__curators=profile)
                    )
                else:
                    return 0
        elif not self.request.user.is_superuser:
            profile = getattr(self.request, "profile", None)
            if profile:
                pending_base = pending_base.filter(
                    Q(quiz__authors=profile) | Q(quiz__curators=profile)
                )
            else:
                return 0

        return pending_base.distinct().count()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pending_count = self.get_pending_grading_count()
        context["pending_grading_count"] = pending_count
        user = self.request.user
        context["show_grading_tab"] = user.is_authenticated and (
            user.is_superuser
            or pending_count > 0
            or Quiz.objects.filter(
                Q(authors=self.request.profile) | Q(curators=self.request.profile)
            ).exists()
        )
        return context


# =============================================================================
# Question Bank Views (Teachers/TAs only)
# =============================================================================


class QuestionBankList(
    LoginRequiredMixin,
    PendingGradingCountMixin,
    QueryStringSortMixin,
    DiggPaginatorMixin,
    TitleMixin,
    ListView,
):
    """List all questions with filters (type, created_by, tags), search by name/tags.

    Access control similar to Problem list:
    - Public questions are visible to all authenticated users
    - Private questions are listed only for their authors and curators

    In contest mode: Shows only questions from quizzes in the current contest.
    """

    model = QuizQuestion
    template_name = "quiz/question_bank/list.html"
    context_object_name = "questions"
    title = gettext_lazy("Question Bank")
    paginate_by = 50
    all_sorts = frozenset(("id", "title", "question_type", "is_public", "created_at"))
    default_sort = "-created_at"
    default_desc = frozenset(("created_at", "is_public"))

    @property
    def in_contest(self):
        """Check if user is currently in a contest"""
        return (
            self.request.user.is_authenticated
            and self.request.profile.current_contest is not None
            and self.request.in_contest
        )

    @property
    def selected_authors(self):
        return list(dict.fromkeys(filter(None, self.request.GET.getlist("author"))))

    def get_queryset(self):
        queryset = question_bank_visible_questions(self.request).prefetch_related(
            "authors__user"
        )

        # Filter by search term
        search = self.request.GET.get("search", "").strip()
        if search:
            question_id = _parse_question_id_search(search)
            search_filter = (
                Q(title__icontains=search)
                | Q(tags__icontains=search)
                | Q(content__icontains=search)
                | choice_text_search(search)
            )
            if question_id is not None:
                search_filter |= Q(id=question_id)
            queryset = queryset.filter(search_filter)

        # Filter by question type
        question_type = self.request.GET.get("type", "")
        if question_type:
            queryset = queryset.filter(question_type=question_type)

        # Filter by author
        authors = self.selected_authors
        if authors:
            queryset = queryset.filter(authors__user__username__in=authors)

        # Filter by public status (only applies if user can see both)
        is_public = self.request.GET.get("public", "")
        if is_public == "true":
            queryset = queryset.filter(is_public=True)
        elif is_public == "false":
            queryset = queryset.filter(is_public=False)

        order = getattr(self, "order", self.default_sort)
        if order.lstrip("-") == "id":
            return queryset.order_by(order)
        return queryset.order_by(order, "-id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["search"] = self.request.GET.get("search", "")
        context["selected_type"] = self.request.GET.get("type", "")
        context["selected_authors"] = self.selected_authors
        context["question_types"] = QuizQuestionType.choices
        context["page_type"] = "questions"
        context["in_contest"] = self.in_contest
        # Check if user can create questions (teacher/TA/admin)
        context["can_create"] = self._can_create_questions()
        if self.in_contest:
            context["current_contest"] = self.request.profile.current_contest.contest

        # Add pagination context for query parameter pagination
        context.update(self.get_sort_context())
        context.update(self.get_sort_paginate_context())

        return context

    def _can_create_questions(self):
        """Check if user can create new questions (any authenticated user)"""
        return self.request.user.is_authenticated


class QuizQuestionForm(AuthorManagedRoleFieldsMixin, forms.ModelForm):
    """Form for creating/editing quiz questions with markdown support."""

    role_fields = ("authors", "curators")
    role_error_message = gettext_lazy(
        "Only question authors can change authors or curators."
    )

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        self._setup_role_fields()
        configure_question_content_field(self)

    def clean(self):
        cleaned_data = super().clean()
        self._validate_role_field_changes()

        validate_question_data(self.instance, cleaned_data)
        return cleaned_data

    class Meta:
        model = QuizQuestion
        fields = [
            "title",
            "question_type",
            "content",
            "choices",
            "correct_answers",
            "grading_strategy",
            "multiple_true_false_score_table",
            "shuffle_choices",
            "tags",
            "is_public",
            "explanation",
        ]
        help_texts = {
            "title": "",
            "content": "",
            "choices": "",
            "correct_answers": "",
            "shuffle_choices": "",
            "is_public": gettext_lazy(
                "Signed-in users can view public questions, including their answers and explanation."
            ),
        }
        widgets = {
            "content": HeavyPreviewPageDownWidget(
                preview=reverse_lazy("blog_preview"),
                attrs={"style": "max-width: 100%"},
            ),
            "explanation": HeavyPreviewPageDownWidget(
                preview=reverse_lazy("blog_preview"),
                attrs={"style": "max-width: 100%"},
            ),
        }


logger = logging.getLogger(__name__)


class QuizAIMixin:
    """Mixin that adds AI features (markdown improvement, explanation generation) to quiz views.
    Intercepts AJAX POSTs before normal form processing."""

    def handle_improve_question_markdown(self, request):
        """Handle AI markdown improvement request — dispatches async Celery task"""
        try:
            if not can_use_ai_features(request.user):
                return JsonResponse({"success": False, "error": "Permission denied"})

            content = request.POST.get("content", "").strip()
            choices_json = request.POST.get("choices", "").strip()
            if not has_question_text(content, choices_json):
                return JsonResponse({"success": False, "error": "No content provided"})

            task = improve_question_markdown_task.delay(
                content, choices_json, user_id=request.user.id
            )

            return JsonResponse(
                {
                    "success": True,
                    "task_id": task.id,
                    "status": "processing",
                }
            )

        except Exception as e:
            logger.error(f"Error in quiz AI markdown improvement: {e}")
            return JsonResponse(
                {"success": False, "error": "An unexpected error occurred"}
            )

    def handle_generate_explanation(self, request):
        """Handle AI explanation generation/improvement — dispatches async Celery task"""
        try:
            if not can_use_ai_features(request.user):
                return JsonResponse({"success": False, "error": "Permission denied"})

            question_content = request.POST.get("content", "").strip()
            choices_json = request.POST.get("choices", "")
            if not has_question_text(question_content, choices_json):
                return JsonResponse(
                    {"success": False, "error": "No question content provided"}
                )

            question_type = request.POST.get("question_type", "MC")
            correct_answers_json = request.POST.get("correct_answers", "")
            existing_explanation = request.POST.get("explanation", "").strip()
            rough_ideas = request.POST.get("rough_ideas", "").strip()

            task = generate_question_explanation_task.delay(
                question_content=question_content,
                question_type=question_type,
                choices_json=choices_json,
                correct_answers_json=correct_answers_json,
                existing_explanation=existing_explanation,
                rough_ideas=rough_ideas,
                user_id=request.user.id,
            )

            return JsonResponse(
                {
                    "success": True,
                    "task_id": task.id,
                    "status": "processing",
                }
            )

        except Exception as e:
            logger.error(f"Error in quiz AI explanation generation: {e}")
            return JsonResponse(
                {"success": False, "error": "An unexpected error occurred"}
            )


class QuestionBankCreate(
    LoginRequiredMixin,
    QuizEditorMixin,
    QuizAIMixin,
    PendingGradingCountMixin,
    TitleMixin,
    CreateView,
):
    """Create new question + choices. Any authenticated user can create questions."""

    model = QuizQuestion
    template_name = "quiz/question_bank/create.html"
    title = gettext_lazy("Create Question")
    form_class = QuizQuestionForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if not self.request.user.is_superuser:
            form.fields["is_public"].disabled = True
        return form

    def get_success_url(self):
        return reverse("question_bank_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "questions"
        return context

    def post(self, request, *args, **kwargs):
        if request.POST.get("improve_question_markdown") == "1":
            return self.handle_improve_question_markdown(request)
        if request.POST.get("generate_explanation") == "1":
            return self.handle_generate_explanation(request)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        with transaction.atomic():
            self.object = form.save(commit=False)
            if not self.request.user.is_superuser:
                self.object.is_public = False
            self.object.save()
            form.save_m2m()
            # Add creator as author
            self.object.authors.add(self.request.profile)
        messages.success(self.request, _("Question created successfully."))
        return HttpResponseRedirect(self.get_success_url())


class QuestionBankEdit(
    LoginRequiredMixin,
    QuestionEditorMixin,
    QuizAIMixin,
    PendingGradingCountMixin,
    TitleMixin,
    UpdateView,
):
    """Edit question + choices."""

    model = QuizQuestion
    template_name = "quiz/question_bank/edit.html"
    form_class = QuizQuestionForm

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        self._original_is_public = obj.is_public
        return obj

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if not self.request.user.is_superuser:
            # If currently private, disable (can't set public without admin)
            # If currently public, allow unchecking (public -> private is ok)
            if not self._original_is_public:
                form.fields["is_public"].disabled = True
        return form

    def get_title(self):
        return _("Edit Question: %s") % self.object.title

    def get_success_url(self):
        return reverse("question_bank_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "questions"
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if request.POST.get("improve_question_markdown") == "1":
            return self.handle_improve_question_markdown(request)
        if request.POST.get("generate_explanation") == "1":
            return self.handle_generate_explanation(request)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        if not self.request.user.is_superuser:
            # Non-superusers cannot set private -> public
            if not self._original_is_public:
                form.instance.is_public = False
        grading_changed = bool(
            {"correct_answers", "grading_strategy", "multiple_true_false_score_table"}
            & set(form.changed_data)
        )
        has_submitted_answers = (
            grading_changed
            and self.object.answers.filter(attempt__is_submitted=True).exists()
        )
        messages.success(self.request, _("Question updated successfully."))
        response = super().form_valid(form)
        if has_submitted_answers:
            messages.warning(
                self.request,
                _(
                    "The scoring rules changed. Existing attempt scores were not regraded."
                ),
            )
        return response


def _visible_quizzes_using_question(request, question):
    quizzes = Quiz.objects.filter(quiz_questions__question=question)
    if not request.user.is_superuser:
        profile = request.profile
        # Match the standalone quiz detail page's access rules.
        accessible = (
            Q(is_public=True)
            | Q(authors=profile)
            | Q(curators=profile)
            | Q(testers=profile)
        )
        if getattr(request, "in_contest", False) and profile.current_contest_id:
            accessible |= Q(
                contest_quizzes__contest__users__id=profile.current_contest_id
            )
        quizzes = quizzes.filter(accessible)
    return list(quizzes.only("title", "code").distinct())


class QuestionBankDetail(
    LoginRequiredMixin,
    QuestionAccessMixin,
    PendingGradingCountMixin,
    TitleMixin,
    DetailView,
):
    """View question details (read-only preview).

    Access control similar to Problem:
    - Public questions can be viewed by any authenticated user
    - Private questions can only be viewed by authors, curators, or superusers
    """

    model = QuizQuestion
    template_name = "quiz/question_bank/detail.html"
    context_object_name = "question"

    def get_title(self):
        return self.object.title

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["can_edit"] = self.object.is_editable_by(self.request.user)
        context["accepted_answers"] = []
        context["show_correct_answers"] = bool(self.object.correct_answers)
        if self.object.question_type == "SA":
            context["accepted_answers"] = _get_short_answer_accepted_answers(
                self.object.correct_answers
            )
            context["show_correct_answers"] = bool(context["accepted_answers"])
        visible_quizzes = _visible_quizzes_using_question(self.request, self.object)
        context["used_in_quizzes"] = visible_quizzes
        context["is_used"] = context["can_edit"] and (
            bool(visible_quizzes) or self.object.question_assignments.exists()
        )
        context["page_type"] = "questions"
        return context


class QuestionBankDelete(
    LoginRequiredMixin, QuestionEditorMixin, TitleMixin, DeleteView
):
    """Delete question (confirm modal, check if used in quizzes)."""

    model = QuizQuestion
    template_name = "quiz/question_bank/delete.html"

    def get_title(self):
        return _("Delete Question: %s") % self.object.title

    def get_success_url(self):
        return reverse("question_bank_list")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        visible_quizzes = _visible_quizzes_using_question(self.request, self.object)
        context["used_in_quizzes"] = visible_quizzes
        context["is_used"] = (
            bool(visible_quizzes) or self.object.question_assignments.exists()
        )
        return context

    def form_valid(self, form):
        return self._delete_question()

    def delete(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self._delete_question()

    def _delete_question(self):
        with transaction.atomic():
            self.object = get_object_or_404(
                QuizQuestion.objects.select_for_update(), pk=self.object.pk
            )
            if self.object.question_assignments.exists():
                messages.error(
                    self.request,
                    _(
                        "Cannot delete: This question is used in one or more quizzes. Remove it from those quizzes first."
                    ),
                )
                return redirect("question_bank_detail", pk=self.object.pk)

            self.object.delete()
        messages.success(self.request, _("Question deleted successfully."))
        return HttpResponseRedirect(self.get_success_url())


# =============================================================================
# Quiz Management Views (Teachers/TAs only)
# =============================================================================


class QuizList(
    PendingGradingCountMixin,
    DiggPaginatorMixin,
    TitleMixin,
    ListView,
):
    """List all quizzes.

    In contest mode: Shows only quizzes from the current contest (accessible to all participants).
    Outside contest mode: Shows public quizzes + quizzes the user can edit.
    Anonymous users can see public quizzes.
    """

    model = Quiz
    template_name = "quiz/list.html"
    context_object_name = "quizzes"
    title = gettext_lazy("Quizzes")
    paginate_by = 50

    @property
    def in_contest(self):
        """Check if user is currently in a contest"""
        return (
            self.request.user.is_authenticated
            and self.request.profile.current_contest is not None
            and self.request.in_contest
        )

    def get_queryset(self):
        # In contest mode, show only quizzes from the current contest
        if self.in_contest:
            participation = self.request.profile.current_contest
            contest_quiz_ids = participation.contest.contest_problems.filter(
                quiz__isnull=False
            ).values_list("quiz_id", flat=True)
            queryset = Quiz.objects.filter(id__in=contest_quiz_ids)
        else:
            # Outside contest mode, show public quizzes and quizzes the user can edit
            queryset = Quiz.objects.all()

            if not self.request.user.is_authenticated:
                # Anonymous users can only see public quizzes
                queryset = queryset.filter(is_public=True)
            else:
                # Public quizzes plus explicit author, curator, or tester access
                profile = self.request.profile
                queryset = queryset.filter(
                    Q(is_public=True)
                    | Q(authors=profile)
                    | Q(curators=profile)
                    | Q(testers=profile)
                ).distinct()

        # Filter by search term
        search = self.request.GET.get("search", "").strip()
        if search:
            queryset = queryset.filter(
                Q(code__icontains=search) | Q(title__icontains=search)
            )

        return queryset.annotate(
            question_count=Count("quiz_questions", distinct=True)
        ).order_by("-created_at")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["search"] = self.request.GET.get("search", "")
        context["in_contest"] = self.in_contest

        # Add best scores and attempt counts for authenticated users
        if self.request.user.is_authenticated:
            profile = self.request.profile
            quizzes = context.get("quizzes", [])
            quiz_ids = [q.id for q in quizzes]

            best_scores = {}
            attempt_counts = {}
            quiz_points = {}

            attempt_filter = {
                "user": profile,
                "quiz_id__in": quiz_ids,
                "is_submitted": True,
            }
            if self.in_contest:
                attempt_filter["contest_participation"] = profile.current_contest
            else:
                # Standalone: only standalone attempts
                attempt_filter["lesson_quiz__isnull"] = True
                attempt_filter["contest_participation__isnull"] = True

            attempt_stats = (
                QuizAttempt.objects.filter(**attempt_filter)
                .values("quiz_id")
                .annotate(best_score=Max("score"), attempt_count=Count("id"))
            )
            for stats in attempt_stats:
                quiz_id = stats["quiz_id"]
                if stats["best_score"] is not None:
                    best_scores[quiz_id] = float(stats["best_score"])
                attempt_counts[quiz_id] = stats["attempt_count"]

            # Get quiz points from contest if in contest mode
            if self.in_contest:
                participation = self.request.profile.current_contest
                quiz_points = dict(
                    participation.contest.contest_problems.filter(
                        quiz_id__in=quiz_ids
                    ).values_list("quiz_id", "points")
                )
                context["current_contest"] = participation.contest

            context["best_scores"] = best_scores
            context["attempt_counts"] = attempt_counts
            context["quiz_points"] = quiz_points
        else:
            context["best_scores"] = {}
            context["attempt_counts"] = {}
            context["quiz_points"] = {}

        context["page_type"] = "list"

        # Add pagination context for query parameter pagination
        context.update(paginate_query_context(self.request))

        return context


class QuizCreateForm(forms.ModelForm):
    """Form for creating quiz with proper widgets for ManyToMany fields."""

    class Meta:
        help_texts = {"title": "", "description": "", "shuffle_questions": ""}
        model = Quiz
        fields = [
            "code",
            "title",
            "description",
            "time_limit",
            "shuffle_questions",
            "is_shown_correctness",
            "is_shown_answer",
            "is_public",
            "authors",
            "curators",
            "testers",
        ]
        widgets = {
            "authors": HeavySelect2MultipleWidget(
                data_view="profile_select2", attrs={"style": "width: 100%"}
            ),
            "curators": HeavySelect2MultipleWidget(
                data_view="profile_select2", attrs={"style": "width: 100%"}
            ),
            "testers": HeavySelect2MultipleWidget(
                data_view="profile_select2", attrs={"style": "width: 100%"}
            ),
            "description": HeavyPreviewPageDownWidget(
                preview=reverse_lazy("blog_preview"),
                attrs={"style": "max-width: 100%"},
            ),
        }


class QuizCreate(
    LoginRequiredMixin,
    QuizEditorMixin,
    PendingGradingCountMixin,
    TitleMixin,
    CreateView,
):
    """Create quiz (similar to contest create UI). Any authenticated user can create quizzes."""

    model = Quiz
    template_name = "quiz/create.html"
    title = gettext_lazy("Create Quiz")
    form_class = QuizCreateForm

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if not self.request.user.is_superuser:
            form.fields["is_public"].disabled = True
        return form

    def get_success_url(self):
        return reverse("quiz_edit", args=[self.object.code])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "create"
        return context

    def form_valid(self, form):
        with transaction.atomic(), revisions.create_revision():
            self.object = form.save(commit=False)
            if not self.request.user.is_superuser:
                self.object.is_public = False
            self.object.save()
            form.save_m2m()
            # Add creator as author
            self.object.authors.add(self.request.profile)

            # Process question data from the form
            question_data = self.request.POST.get("question_data")
            if question_data:
                try:
                    questions = json.loads(question_data)
                    for order, q_data in enumerate(questions):
                        question_id = q_data.get("questionId")
                        points = max(0, min(1000, int(q_data.get("points", 1))))
                        if question_id:
                            try:
                                qs = QuizQuestion.objects.filter(pk=question_id)
                                if not self.request.user.is_superuser:
                                    profile = self.request.profile
                                    qs = qs.filter(
                                        Q(is_public=True)
                                        | Q(authors=profile)
                                        | Q(curators=profile)
                                    )
                                question = qs.get()
                                QuizQuestionAssignment.objects.create(
                                    quiz=self.object,
                                    question=question,
                                    points=points,
                                    order=order,
                                )
                            except QuizQuestion.DoesNotExist:
                                pass
                except (json.JSONDecodeError, KeyError):
                    pass

            revisions.set_comment(_("Created quiz"))
            revisions.set_user(self.request.user)

        if self.object.quiz_questions.exists():
            messages.success(
                self.request, _("Quiz created successfully with questions.")
            )
        else:
            messages.success(
                self.request, _("Quiz created successfully. Now add questions.")
            )
        return HttpResponseRedirect(self.get_success_url())


class QuizEditForm(AuthorManagedRoleFieldsMixin, forms.ModelForm):
    """Form for editing quiz with proper widgets for ManyToMany fields."""

    question_changes = forms.JSONField(required=False, widget=forms.HiddenInput)

    role_error_message = gettext_lazy(
        "Only quiz authors can change authors, curators, or testers."
    )

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        self._setup_role_fields()

    def clean(self):
        cleaned_data = super().clean()
        self._validate_role_field_changes()
        return cleaned_data

    def clean_question_changes(self):
        changes = self.cleaned_data["question_changes"]
        if changes is None:
            return {}

        identifier = forms.IntegerField(min_value=1)
        points = forms.IntegerField(min_value=0, max_value=MAX_QUESTION_POINTS)

        def ids(key):
            values = changes.get(key, [])
            if not isinstance(values, list):
                raise ValidationError(_("Invalid question changes."))
            return list(dict.fromkeys(identifier.clean(value) for value in values))

        try:
            added = changes.get("added", [])
            if not isinstance(added, list):
                raise ValidationError(_("Invalid question changes."))
            normalized = {
                "added": [
                    {
                        "questionId": identifier.clean(row["questionId"]),
                        "points": points.clean(row.get("points", 1)),
                    }
                    for row in added
                ],
                "removed": ids("removed"),
                "updated": {
                    identifier.clean(key): {"points": points.clean(row["points"])}
                    for key, row in changes.get("updated", {}).items()
                    if "points" in row
                },
                "question_order": (
                    ids("question_order") if "question_order" in changes else None
                ),
                "order": ids("order"),
            }
            return normalized if any(normalized.values()) else {}
        except (AttributeError, KeyError, TypeError):
            raise ValidationError(_("Invalid question changes."))

    class Meta:
        help_texts = {"title": "", "description": "", "shuffle_questions": ""}
        model = Quiz
        fields = [
            "code",
            "title",
            "description",
            "time_limit",
            "shuffle_questions",
            "is_shown_correctness",
            "is_shown_answer",
            "is_public",
            "authors",
            "curators",
            "testers",
        ]
        widgets = {
            "authors": HeavySelect2MultipleWidget(
                data_view="profile_select2", attrs={"style": "width: 100%"}
            ),
            "curators": HeavySelect2MultipleWidget(
                data_view="profile_select2", attrs={"style": "width: 100%"}
            ),
            "testers": HeavySelect2MultipleWidget(
                data_view="profile_select2", attrs={"style": "width: 100%"}
            ),
            "description": HeavyPreviewPageDownWidget(
                preview=reverse_lazy("blog_preview"),
                attrs={"style": "max-width: 100%"},
            ),
        }


class QuizEdit(
    LoginRequiredMixin,
    QuizObjectEditorMixin,
    PendingGradingCountMixin,
    TitleMixin,
    UpdateView,
):
    """Edit quiz settings + assign questions."""

    model = Quiz
    template_name = "quiz/edit.html"
    slug_field = "code"
    slug_url_kwarg = "code"
    form_class = QuizEditForm

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        self._original_is_public = obj.is_public
        return obj

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if not self.request.user.is_superuser:
            # If currently private, disable (can't set public without admin)
            # If currently public, allow unchecking (public -> private is ok)
            if not self._original_is_public:
                form.fields["is_public"].disabled = True
        return form

    def get_title(self):
        return _("Edit Quiz: %s") % self.object.title

    def get_success_url(self):
        return reverse("quiz_edit", args=[self.object.code])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "edit"
        context["quiz"] = self.object
        context["can_edit"] = True
        # Get assigned questions
        context["assigned_questions"] = (
            QuizQuestionAssignment.objects.filter(quiz=self.object)
            .select_related("question")
            .order_by("order", "id")
        )
        changes = getattr(context["form"], "cleaned_data", {}).get("question_changes")
        if changes:
            questions = self._get_added_questions(changes)
            context["question_draft"] = {
                **changes,
                "added": [
                    {
                        **row,
                        "title": questions[row["questionId"]].title,
                        "type": questions[
                            row["questionId"]
                        ].get_question_type_display(),
                        "type_code": questions[row["questionId"]].question_type,
                    }
                    for row in changes["added"]
                    if row["questionId"] in questions
                ],
            }
        return context

    def _get_added_questions(self, changes):
        questions = QuizQuestion.objects.filter(
            pk__in=[row["questionId"] for row in changes["added"]]
        )
        if not self.request.user.is_superuser:
            profile = self.request.profile
            questions = questions.filter(
                Q(is_public=True) | Q(authors=profile) | Q(curators=profile)
            ).distinct()
        return {question.pk: question for question in questions}

    def form_valid(self, form):
        with transaction.atomic(), revisions.create_revision():
            changes = form.cleaned_data["question_changes"]
            if changes:
                Quiz.objects.select_for_update().only("pk").get(pk=self.object.pk)
                questions = self._get_added_questions(changes)
                if any(row["questionId"] not in questions for row in changes["added"]):
                    form.add_error(
                        None, _("Some selected questions are no longer available.")
                    )
                    return self.form_invalid(form)

            if not self.request.user.is_superuser:
                # Non-superusers cannot set private -> public
                if not self._original_is_public:
                    form.instance.is_public = False
            revisions.set_comment(_("Edited from site"))
            revisions.set_user(self.request.user)
            response = super().form_valid(form)

            if changes:
                self._apply_question_changes(changes, questions)

        messages.success(self.request, _("Quiz updated successfully."))
        return response

    def _apply_question_changes(self, changes, questions):
        quiz = self.object
        quiz.quiz_questions.filter(pk__in=changes["removed"]).delete()
        assignments = list(quiz.quiz_questions.order_by("order", "id"))
        assigned_question_ids = {assignment.question_id for assignment in assignments}

        for row in changes["added"]:
            question_id = row["questionId"]
            if question_id not in assigned_question_ids:
                assignment = QuizQuestionAssignment(
                    quiz=quiz, question=questions[question_id], points=row["points"]
                )
                assigned_question_ids.add(question_id)
                assignments.append(assignment)

        ordered = changes["question_order"]
        if ordered is None:
            # An editor page opened before this update submits saved assignment IDs.
            assignment_questions = {row.id: row.question_id for row in assignments}
            ordered = [
                assignment_questions[row_id]
                for row_id in changes["order"]
                if row_id in assignment_questions
            ]
        positions = {question_id: index for index, question_id in enumerate(ordered)}
        assignments.sort(key=lambda row: positions.get(row.question_id, len(positions)))

        for index, assignment in enumerate(assignments):
            points = (
                changes["updated"]
                .get(assignment.id, {})
                .get("points", assignment.points)
            )
            if assignment.pk is None:
                assignment.order = index
                assignment.save()
            elif assignment.order != index or assignment.points != points:
                assignment.order = index
                assignment.points = points
                assignment.save(update_fields=["order", "points"])


class QuizLog(
    LoginRequiredMixin,
    QuizObjectEditorMixin,
    RevisionDiffMixin,
    TitleMixin,
    SingleObjectMixin,
    ListView,
):
    model = Quiz
    template_name = "quiz/log.html"
    context_object_name = None
    slug_field = "code"
    slug_url_kwarg = "code"
    paginate_by = 50
    text_diff_fields = {"description"}
    id_fields = {
        "authors": ("judge.Profile", "user__username"),
        "curators": ("judge.Profile", "user__username"),
        "testers": ("judge.Profile", "user__username"),
    }
    profile_fields = {"authors", "curators", "testers"}
    skip_fields = {"id"}
    assignment_fields = ("question", "order", "points")

    def get_object(self, queryset=None):
        if not hasattr(self, "object"):
            self.object = get_object_or_404(Quiz, code=self.kwargs[self.slug_url_kwarg])
        return self.object

    def get_title(self):
        return _("Edit history for %s") % self.object.title

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        quiz_versions = list(
            Version.objects.get_for_object(self.object)
            .select_related("revision__user__profile")
            .order_by("-revision__date_created", "-id")
        )
        raw_fields = [self._get_raw_fields(version) for version in quiz_versions]
        self._name_cache = self._build_name_cache(raw_fields)

        for i, version in enumerate(quiz_versions):
            version.object_type = "quiz"
            if i < len(quiz_versions) - 1:
                version.changes = self._compute_changes(
                    raw_fields[i + 1], raw_fields[i], model=Quiz
                )
            else:
                version.changes = []

        assignment_versions = self._get_assignment_history_entries(quiz_versions)
        assignment_revision_ids = {
            version.revision_id for version in assignment_versions
        }
        quiz_versions = [
            version
            for version in quiz_versions
            if version.changes or version.revision_id not in assignment_revision_ids
        ]
        all_versions = quiz_versions + assignment_versions
        all_versions.sort(
            key=lambda version: version.revision.date_created, reverse=True
        )
        return all_versions

    def _get_assignment_history_entries(self, quiz_versions):
        revision_ids = {version.revision_id for version in quiz_versions}
        if not revision_ids:
            return []

        assignment_content_type = ContentType.objects.get_for_model(
            QuizQuestionAssignment
        )
        candidate_versions = list(
            Version.objects.filter(
                content_type=assignment_content_type,
                db=self.object._state.db,
                revision_id__in=revision_ids,
            )
            .select_related("revision__user__profile")
            .order_by("-id")
        )
        assignment_versions = []
        for version in candidate_versions:
            raw_fields = self._get_raw_fields(version)
            if raw_fields.get("quiz") == self.object.id:
                version._raw_fields = raw_fields
                assignment_versions.append(version)

        if not assignment_versions:
            return []

        object_ids = {version.object_id for version in assignment_versions}
        all_assignment_versions = []
        for version in Version.objects.filter(
            content_type=assignment_content_type,
            db=self.object._state.db,
            object_id__in=object_ids,
        ).order_by("id"):
            raw_fields = self._get_raw_fields(version)
            if raw_fields.get("quiz") == self.object.id:
                all_assignment_versions.append((version, raw_fields))

        versions_by_object = defaultdict(list)
        latest_version_ids = {}
        question_names = self._build_assignment_question_names(
            [raw_fields for _, raw_fields in all_assignment_versions]
        )
        for version, raw_fields in all_assignment_versions:
            versions_by_object[version.object_id].append((version, raw_fields))
            latest_version_ids[version.object_id] = version.id

        current_assignment_ids = set(
            str(assignment_id)
            for assignment_id in QuizQuestionAssignment.objects.filter(
                quiz=self.object
            ).values_list("id", flat=True)
        )
        entries_by_revision = {}
        for version in assignment_versions:
            changes = self._summarize_assignment_version(
                version,
                version._raw_fields,
                versions_by_object.get(version.object_id, []),
                current_assignment_ids,
                latest_version_ids,
                question_names,
            )
            if not changes:
                continue
            entry = entries_by_revision.setdefault(version.revision_id, version)
            entry.object_type = "quiz_assignment"
            entry.object_label = _("Questions")
            entry.object_label_class = "log-type-solution"
            if entry is version:
                entry.changes = []
            entry.changes.extend(changes)

        return list(entries_by_revision.values())

    def _summarize_assignment_version(
        self,
        version,
        raw_fields,
        object_versions,
        current_assignment_ids,
        latest_version_ids,
        question_names,
    ):
        previous_raw = None
        for other_version, other_raw_fields in object_versions:
            if other_version.id == version.id:
                break
            previous_raw = other_raw_fields

        if (
            version.object_id not in current_assignment_ids
            and latest_version_ids.get(version.object_id) == version.id
        ):
            return [
                {
                    "field": _("Removed question"),
                    "old": self._format_assignment(raw_fields, question_names),
                    "new": "",
                }
            ]

        if previous_raw is None:
            return [
                {
                    "field": _("Added question"),
                    "old": "",
                    "new": self._format_assignment(raw_fields, question_names),
                }
            ]

        changed_fields = [
            self._assignment_field_label(field)
            for field in self.assignment_fields
            if previous_raw.get(field) != raw_fields.get(field)
        ]
        if not changed_fields:
            return []

        return [
            {
                "field": _("Changed question assignment (%(fields)s)")
                % {"fields": ", ".join(changed_fields)},
                "old": self._format_assignment(previous_raw, question_names),
                "new": self._format_assignment(raw_fields, question_names),
            }
        ]

    def _build_assignment_question_names(self, raw_fields_list):
        question_ids = {
            fields.get("question")
            for fields in raw_fields_list
            if fields.get("question")
        }
        return dict(
            QuizQuestion.objects.filter(id__in=question_ids).values_list("id", "title")
        )

    def _assignment_field_label(self, field):
        try:
            return str(QuizQuestionAssignment._meta.get_field(field).verbose_name)
        except Exception:
            return field

    def _format_assignment(self, fields, question_names):
        question_id = fields.get("question")
        question = question_names.get(question_id, str(question_id or ""))
        order = fields.get("order")
        points = fields.get("points")
        parts = [_("question=%(question)s") % {"question": question}]
        if order not in (None, ""):
            parts.append(_("order=%(order)s") % {"order": order})
        if points not in (None, ""):
            parts.append(_("points=%(points)s") % {"points": points})
        return "\n".join(parts)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["quiz"] = self.object
        context["history_entries"] = context.get("object_list", self.object_list)
        context["page_type"] = "log"
        context["can_edit"] = True
        context["page_prefix"] = "?page="
        context["first_page_href"] = reverse("quiz_log", args=[self.object.code])
        context["empty_message"] = _("No edit history available for this quiz.")
        return context


class QuizDelete(LoginRequiredMixin, QuizObjectEditorMixin, TitleMixin, DeleteView):
    """Delete quiz."""

    model = Quiz
    template_name = "quiz/delete.html"
    slug_field = "code"
    slug_url_kwarg = "code"

    def get_title(self):
        return _("Delete Quiz: %s") % self.object.title

    def get_success_url(self):
        return reverse("quiz_list")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Check for existing attempts
        context["attempt_count"] = QuizAttempt.objects.filter(quiz=self.object).count()
        return context

    def delete(self, request, *args, **kwargs):
        messages.success(request, _("Quiz deleted successfully."))
        return super().delete(request, *args, **kwargs)


class QuizRegrade(LoginRequiredMixin, QuizObjectEditorMixin, View):
    """Regrade all attempts for a quiz."""

    def get_object(self):
        return get_object_or_404(Quiz, code=self.kwargs["code"])

    def post(self, request, *args, **kwargs):
        quiz = self.get_object()
        count = quiz.regrade_all_attempts()
        messages.success(
            request, _("Successfully regraded %(count)d attempts.") % {"count": count}
        )
        return redirect("quiz_edit", code=quiz.code)


class QuizAddQuestion(LoginRequiredMixin, QuizObjectEditorMixin, View):
    """AJAX endpoint to add a question to a quiz."""

    def get_object(self):
        return get_object_or_404(Quiz, code=self.kwargs["code"])

    def post(self, request, *args, **kwargs):
        quiz = self.get_object()
        question_id = request.POST.get("question_id")
        points = max(0, min(1000, int(request.POST.get("points", 1))))

        try:
            qs = QuizQuestion.objects.filter(pk=question_id)
            if not request.user.is_superuser:
                profile = request.profile
                qs = qs.filter(
                    Q(is_public=True) | Q(authors=profile) | Q(curators=profile)
                )
            question = qs.get()
        except QuizQuestion.DoesNotExist:
            return JsonResponse({"error": "Question not found"}, status=404)

        # Get next order number
        max_order = (
            QuizQuestionAssignment.objects.filter(quiz=quiz).aggregate(
                max=Max("order")
            )["max"]
            or 0
        )

        if QuizQuestionAssignment.objects.filter(quiz=quiz, question=question).exists():
            return JsonResponse({"error": "Question already in quiz"}, status=400)

        with transaction.atomic(), revisions.create_revision():
            assignment = QuizQuestionAssignment.objects.create(
                quiz=quiz,
                question=question,
                points=points,
                order=max_order + 1,
            )
            revisions.add_to_revision(quiz)
            revisions.set_user(request.user)
            revisions.set_comment(_("Added question to quiz"))

        return JsonResponse(
            {
                "success": True,
                "assignment_id": assignment.id,
                "question_title": question.title,
            }
        )


class QuizRemoveQuestion(LoginRequiredMixin, QuizObjectEditorMixin, View):
    """AJAX endpoint to remove a question from a quiz."""

    def get_object(self):
        return get_object_or_404(Quiz, code=self.kwargs["code"])

    def post(self, request, *args, **kwargs):
        quiz = self.get_object()
        assignment_id = request.POST.get("assignment_id")

        try:
            assignment = QuizQuestionAssignment.objects.get(pk=assignment_id, quiz=quiz)
            with transaction.atomic(), revisions.create_revision():
                assignment.delete()
                revisions.add_to_revision(quiz)
                revisions.set_user(request.user)
                revisions.set_comment(_("Removed question from quiz"))
            return JsonResponse({"success": True})
        except QuizQuestionAssignment.DoesNotExist:
            return JsonResponse({"error": "Assignment not found"}, status=404)


class QuizReorderQuestions(LoginRequiredMixin, QuizObjectEditorMixin, View):
    """AJAX endpoint to reorder questions in a quiz."""

    def get_object(self):
        return get_object_or_404(Quiz, code=self.kwargs["code"])

    def post(self, request, *args, **kwargs):
        quiz = self.get_object()

        try:
            order_data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        changed = False
        with transaction.atomic(), revisions.create_revision():
            for item in order_data:
                try:
                    assignment = QuizQuestionAssignment.objects.get(
                        pk=item["id"], quiz=quiz
                    )
                except QuizQuestionAssignment.DoesNotExist:
                    continue
                if assignment.order == item["order"]:
                    continue
                assignment.order = item["order"]
                assignment.save(update_fields=["order"])
                changed = True
            if changed:
                revisions.add_to_revision(quiz)
                revisions.set_user(request.user)
                revisions.set_comment(_("Reordered quiz questions"))

        return JsonResponse({"success": True})


class QuizUpdatePoints(LoginRequiredMixin, QuizObjectEditorMixin, View):
    """AJAX endpoint to update points for a question in a quiz."""

    def get_object(self):
        return get_object_or_404(Quiz, code=self.kwargs["code"])

    def post(self, request, *args, **kwargs):
        quiz = self.get_object()
        assignment_id = request.POST.get("assignment_id")
        points = request.POST.get("points")

        try:
            points = int(points)
            if points < 0 or points > 1000:
                return JsonResponse(
                    {"error": "Points must be between 0 and 1000"}, status=400
                )
        except (TypeError, ValueError):
            return JsonResponse({"error": "Invalid points value"}, status=400)

        try:
            assignment = QuizQuestionAssignment.objects.get(pk=assignment_id, quiz=quiz)
            with transaction.atomic(), revisions.create_revision():
                assignment.points = points
                assignment.save(update_fields=["points"])
                revisions.add_to_revision(quiz)
                revisions.set_user(request.user)
                revisions.set_comment(_("Updated quiz question points"))
            return JsonResponse({"success": True, "points": points})
        except QuizQuestionAssignment.DoesNotExist:
            return JsonResponse({"error": "Assignment not found"}, status=404)


class QuizSearchQuestions(LoginRequiredMixin, QuizObjectEditorMixin, View):
    """AJAX endpoint to search questions for adding to quiz."""

    def get_object(self):
        return get_object_or_404(Quiz, code=self.kwargs["code"])

    def get(self, request, *args, **kwargs):
        quiz = self.get_object()
        query = request.GET.get("q", "").strip()

        # Get IDs of questions already assigned to this quiz
        assigned_ids = QuizQuestionAssignment.objects.filter(quiz=quiz).values_list(
            "question_id", flat=True
        )

        # Get questions that user can access and are not already in quiz
        questions = QuizQuestion.objects.filter(
            Q(is_public=True) | Q(authors=request.profile) | Q(curators=request.profile)
        ).exclude(id__in=assigned_ids)

        # Filter by search query
        if query:
            question_id = _parse_question_id_search(query)
            search_filter = Q(title__icontains=query) | Q(tags__icontains=query)
            if question_id is not None:
                search_filter |= Q(id=question_id)
            questions = questions.filter(search_filter)

        # Limit results and ensure distinct
        questions = questions.distinct()[:20]

        return JsonResponse(
            {
                "questions": [
                    {
                        "id": q.id,
                        "title": q.title,
                        "type": q.get_question_type_display(),
                        "type_code": q.question_type,
                    }
                    for q in questions
                ]
            }
        )


class QuizValidateQuestions(LoginRequiredMixin, QuizEditorMixin, View):
    """AJAX endpoint to validate question IDs for batch adding to a quiz.

    Accepts POST with JSON body {"ids": [1, 2, 3, ...]}.
    Returns JSON with valid questions and invalid IDs.
    """

    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body)
            ids = data.get("ids", [])
        except (json.JSONDecodeError, AttributeError):
            return JsonResponse({"error": _("Invalid request body.")}, status=400)

        if not isinstance(ids, list) or not ids:
            return JsonResponse({"error": _("No IDs provided.")}, status=400)

        # Sanitize: keep only valid integers
        clean_ids = []
        for item in ids:
            try:
                clean_ids.append(int(item))
            except (ValueError, TypeError):
                continue

        if not clean_ids:
            return JsonResponse({"error": _("No valid IDs provided.")}, status=400)

        # Query accessible questions with the same permission pattern as Select2
        queryset = QuizQuestion.objects.filter(pk__in=clean_ids)
        if not request.user.is_superuser:
            profile = request.user.profile
            queryset = queryset.filter(
                Q(is_public=True)
                | Q(authors__id=profile.id)
                | Q(curators__id=profile.id)
            ).distinct()

        questions_by_id = {question.id: question for question in queryset}
        valid_questions = [
            {
                "id": q.id,
                "title": q.title,
                "type": q.get_question_type_display(),
                "type_code": q.question_type,
            }
            for question_id in dict.fromkeys(clean_ids)
            if (q := questions_by_id.get(question_id)) is not None
        ]
        invalid_ids = [i for i in clean_ids if i not in questions_by_id]

        return JsonResponse(
            {
                "valid": valid_questions,
                "invalid_ids": invalid_ids,
            }
        )


# =============================================================================
# Course Lesson Quiz Views
# =============================================================================


class CourseLessonQuizCreate(
    LoginRequiredMixin, QuizEditorMixin, TitleMixin, CreateView
):
    """Attach quiz to lesson."""

    model = CourseLessonQuiz
    template_name = "quiz/course_lesson/create.html"
    title = gettext_lazy("Add Quiz to Lesson")
    fields = ["quiz", "max_attempts", "points", "order", "is_visible"]

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        self.lesson = self.get_lesson()
        course = self.lesson.course
        if not Course.is_editable_by(course, request.profile):
            raise PermissionDenied(_("You do not have permission to edit this course."))
        return super().dispatch(request, *args, **kwargs)

    def get_lesson(self):
        if not hasattr(self, "lesson"):
            self.lesson = get_object_or_404(CourseLesson, pk=self.kwargs["lesson_id"])
        return self.lesson

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["lesson"] = self.get_lesson()
        if self.request.user.is_superuser:
            context["available_quizzes"] = Quiz.objects.all()[:100]
        else:
            profile = self.request.profile
            context["available_quizzes"] = Quiz.objects.filter(
                Q(is_public=True) | Q(authors=profile) | Q(curators=profile)
            ).distinct()[:100]
        return context

    def form_valid(self, form):
        form.instance.lesson = self.get_lesson()
        messages.success(self.request, _("Quiz added to lesson successfully."))
        return super().form_valid(form)

    def get_success_url(self):
        lesson = self.get_lesson()
        return reverse("course_lesson_detail", args=[lesson.course.slug, lesson.id])


class CourseLessonQuizEdit(LoginRequiredMixin, QuizEditorMixin, TitleMixin, UpdateView):
    """Edit lesson quiz settings (attempts, visibility, points)."""

    model = CourseLessonQuiz
    template_name = "quiz/course_lesson/edit.html"
    pk_url_kwarg = "quiz_id"
    fields = ["max_attempts", "points", "order", "is_visible"]

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        obj = self.get_object()
        if not Course.is_editable_by(obj.lesson.course, request.profile):
            raise PermissionDenied(_("You do not have permission to edit this course."))
        return super().dispatch(request, *args, **kwargs)

    def get_title(self):
        return _("Edit Lesson Quiz Settings")

    def get_success_url(self):
        return reverse(
            "course_lesson_detail",
            args=[self.object.lesson.course.slug, self.object.lesson.id],
        )

    def form_valid(self, form):
        messages.success(self.request, _("Lesson quiz settings updated."))
        return super().form_valid(form)


class CourseLessonQuizDelete(
    LoginRequiredMixin, QuizEditorMixin, TitleMixin, DeleteView
):
    """Remove quiz from lesson."""

    model = CourseLessonQuiz
    template_name = "quiz/course_lesson/delete.html"
    pk_url_kwarg = "quiz_id"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        obj = self.get_object()
        if not Course.is_editable_by(obj.lesson.course, request.profile):
            raise PermissionDenied(_("You do not have permission to edit this course."))
        return super().dispatch(request, *args, **kwargs)

    def get_title(self):
        return _("Remove Quiz from Lesson")

    def get_success_url(self):
        return reverse(
            "course_lesson_detail",
            args=[self.object.lesson.course.slug, self.object.lesson.id],
        )

    def delete(self, request, *args, **kwargs):
        messages.success(request, _("Quiz removed from lesson."))
        return super().delete(request, *args, **kwargs)


# =============================================================================
# Student Views
# =============================================================================


def get_active_contest_quiz(request, quiz):
    if getattr(request, "in_contest", False):
        participation = request.profile.current_contest
        if participation is not None and not participation.spectate:
            contest_quiz = ContestProblem.objects.filter(
                contest_id=participation.contest_id, quiz=quiz
            ).first()
            if contest_quiz is not None:
                return participation, contest_quiz
    return None, None


def get_student_quiz_attempts(profile, quiz, participation):
    return QuizAttempt.objects.filter(
        user=profile,
        quiz=quiz,
        contest_participation=participation,
        lesson_quiz__isnull=True,
    )


class QuizDetail(TitleMixin, DetailView):
    """View quiz info before starting (time limit, num questions, etc.)."""

    model = Quiz
    template_name = "quiz/detail.html"
    slug_field = "code"
    slug_url_kwarg = "code"
    context_object_name = "quiz"

    def get_object(self, queryset=None):
        quiz = super().get_object(queryset)
        in_contest = getattr(self.request, "in_contest", False)
        if not quiz.is_accessible_by(self.request.user, in_contest):
            raise Http404(_("Quiz not found."))
        return quiz

    def get_title(self):
        return self.object.title

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        quiz = self.object

        context["can_edit"] = quiz.is_editable_by(self.request.user)
        context["question_count"] = quiz.get_question_count()
        context["total_points"] = quiz.get_total_points()

        # Get quiz questions for the table display
        context["quiz_questions"] = quiz.get_questions()

        # Provide standalone URLs for templates
        context["start_url"] = reverse("quiz_start", kwargs={"code": quiz.code})
        context["detail_url"] = reverse("quiz_detail", kwargs={"code": quiz.code})

        if self.request.user.is_authenticated:
            participation, contest_quiz = get_active_contest_quiz(self.request, quiz)
            attempts = get_student_quiz_attempts(
                self.request.profile, quiz, participation
            )
            context["in_progress_attempt"] = attempts.filter(is_submitted=False).first()
            if contest_quiz and contest_quiz.max_submissions > 0:
                submitted_count = attempts.filter(is_submitted=True).count()
                context["submission_limit"] = contest_quiz.max_submissions
                context["submissions_left"] = max(
                    contest_quiz.max_submissions - submitted_count, 0
                )

        return context


class QuizStart(LoginRequiredMixin, View):
    """Start new attempt (create QuizAttempt, redirect to take page).

    Permission checks:
    1. Quiz must be accessible by user
    2. If in contest: contest must be active and not ended
    3. If lesson quiz: check max_attempts limit
    4. Multiple tab prevention via session
    """

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        quiz = get_object_or_404(Quiz, code=kwargs["code"])

        in_contest = getattr(request, "in_contest", False)
        if not quiz.is_accessible_by(request.user, in_contest):
            raise Http404(_("Quiz not found."))

        profile = request.profile

        contest_participation, contest_quiz = get_active_contest_quiz(request, quiz)
        attempts = get_student_quiz_attempts(profile, quiz, contest_participation)
        if contest_participation:
            if profile.lock_current_contest_id() != contest_participation.pk:
                raise PermissionDenied(_("Your contest time has ended."))
            if not contest_participation.contest.can_join:
                messages.error(request, _("Contest has not started yet."))
                return redirect("quiz_detail", code=quiz.code)

            if contest_participation.ended:
                messages.error(request, _("Contest has ended."))
                return redirect("quiz_detail", code=quiz.code)

            time_remaining = contest_participation.time_remaining
            if time_remaining is None or time_remaining.total_seconds() <= 0:
                messages.error(request, _("Your contest time has ended."))
                return redirect("quiz_detail", code=quiz.code)

            if (
                contest_quiz.max_submissions > 0
                and attempts.filter(is_submitted=True).count()
                >= contest_quiz.max_submissions
            ):
                messages.error(
                    request,
                    _(
                        "You have reached the maximum number of attempts (%d) for this quiz."
                    )
                    % contest_quiz.max_submissions,
                )
                return redirect("quiz_detail", code=quiz.code)

        existing = attempts.filter(is_submitted=False).first()
        if existing:
            # Multiple tab prevention: store attempt ID in session
            request.session[f"quiz_attempt_{quiz.code}"] = existing.id
            return redirect("quiz_take", code=quiz.code, attempt_id=existing.id)

        # The model snapshots the exact contest deadline, without minute rounding.
        time_limit = quiz.time_limit or 0

        # Create new standalone/contest attempt (no lesson context)
        attempt = QuizAttempt.objects.create(
            user=profile,
            quiz=quiz,
            attempt_number=QuizAttempt.objects.filter(user=profile, quiz=quiz).count()
            + 1,
            time_limit_minutes=time_limit,
            contest_participation=contest_participation,
        )

        # Multiple tab prevention: store attempt ID in session
        request.session[f"quiz_attempt_{quiz.code}"] = attempt.id

        return redirect("quiz_take", code=quiz.code, attempt_id=attempt.id)

    def get(self, request, *args, **kwargs):
        return redirect("quiz_detail", code=kwargs["code"])


class QuizTake(LoginRequiredMixin, TitleMixin, DetailView):
    """Take quiz interface (show questions, accept answers).

    Security features:
    - Server-side time enforcement
    - Multiple tab prevention via session
    - Contest time validation
    """

    model = QuizAttempt
    template_name = "quiz/take.html"
    context_object_name = "attempt"
    pk_url_kwarg = "attempt_id"

    def get_title(self):
        return _("Taking: %s") % self.object.quiz.title

    def get_object(self, queryset=None):
        attempt = get_object_or_404(
            QuizAttempt, pk=self.kwargs["attempt_id"], quiz__code=self.kwargs["code"]
        )

        if attempt.user != self.request.profile:
            raise PermissionDenied(_("This is not your attempt."))

        if attempt.is_submitted:
            # Redirect to results
            return redirect(
                "quiz_result", code=attempt.quiz.code, attempt_id=attempt.id
            )

        # Server-side time enforcement: check if expired and auto-submit
        if attempt.is_expired():
            attempt.auto_submit()
            messages.info(
                self.request,
                _("Time has expired. Your quiz has been submitted automatically."),
            )
            return redirect(
                "quiz_result", code=attempt.quiz.code, attempt_id=attempt.id
            )

        # Contest time enforcement
        if attempt.contest_participation and not attempt.deadline_initialized:
            participation = attempt.contest_participation
            if participation.ended:
                attempt.auto_submit()
                messages.info(
                    self.request,
                    _("Contest has ended. Your quiz has been submitted automatically."),
                )
                return redirect(
                    "quiz_result", code=attempt.quiz.code, attempt_id=attempt.id
                )

            time_remaining = participation.time_remaining
            if time_remaining is None or time_remaining.total_seconds() <= 0:
                attempt.auto_submit()
                messages.info(
                    self.request,
                    _(
                        "Your contest time has ended. Your quiz has been submitted automatically."
                    ),
                )
                return redirect(
                    "quiz_result", code=attempt.quiz.code, attempt_id=attempt.id
                )

        return attempt

    def get(self, request, *args, **kwargs):
        result = self.get_object()
        if isinstance(result, HttpResponseRedirect):
            return result
        self.object = result

        # Multiple tab prevention: check session
        session_attempt_id = request.session.get(
            f"quiz_attempt_{self.object.quiz.code}"
        )
        if session_attempt_id and session_attempt_id != self.object.id:
            # User has a different attempt in session - warn them
            messages.warning(
                request,
                _(
                    "Warning: You may have this quiz open in another tab. Only one tab should be active."
                ),
            )

        # Update session with current attempt
        request.session[f"quiz_attempt_{self.object.quiz.code}"] = self.object.id

        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        attempt = self.object
        quiz = attempt.quiz

        context["quiz"] = quiz
        # Get assignments (includes question and points)
        # Template expects 'questions' to be assignments (each has .question and .points)
        assignments = attempt.get_question_assignments()
        context["questions"] = assignments
        context["question_count"] = len(assignments)
        answers = QuizAnswer.objects.filter(attempt=attempt).prefetch_related("files")
        context["answers"] = {a.question_id: a for a in answers}
        context["time_remaining"] = attempt.time_remaining()
        context["has_time_limit"] = attempt.get_deadline() is not None

        # Provide standalone URLs for templates
        context["save_url"] = reverse(
            "quiz_save_answer",
            kwargs={"code": quiz.code, "attempt_id": attempt.id},
        )
        context["upload_url"] = reverse(
            "quiz_upload_file",
            kwargs={"code": quiz.code, "attempt_id": attempt.id},
        )
        context["submit_url"] = reverse(
            "quiz_submit",
            kwargs={"code": quiz.code, "attempt_id": attempt.id},
        )
        context["result_url"] = reverse(
            "quiz_result",
            kwargs={"code": quiz.code, "attempt_id": attempt.id},
        )

        # Build uploaded files dict for essay questions: {question_id: [file_info, ...]}
        uploaded_files = {}
        for answer in answers:
            if answer.files.exists():
                uploaded_files[answer.question_id] = [
                    {
                        "id": f.id,
                        "filename": f.original_filename,
                        "size": f.get_file_size(),
                        "url": f.file.url if f.file else None,
                        "extension": f.get_file_extension(),
                    }
                    for f in answer.files.all()
                ]
        context["uploaded_files"] = uploaded_files

        return context


class QuizAttemptStatus(LoginRequiredMixin, View):
    """Owner-only, read-only status; no answers or grading information exposed."""

    def handle_no_permission(self):
        return JsonResponse({"is_authenticated": False}, status=401)

    def get(self, request, *args, **kwargs):
        attempt = get_object_or_404(
            QuizAttempt.objects.select_related("contest_participation__contest"),
            pk=kwargs["attempt_id"],
            quiz__code=kwargs["code"],
            user=request.profile,
        )
        response = JsonResponse(
            {
                "is_submitted": attempt.is_submitted,
                "deadline": attempt.get_deadline(),
                "server_now": timezone.now(),
            }
        )
        response["Cache-Control"] = "no-store"
        return response


class QuizSaveAnswer(LoginRequiredMixin, View):
    """AJAX endpoint to save a single answer.

    Server-side time enforcement:
    - Rejects answers after quiz time limit expires
    - Rejects answers after contest time ends
    """

    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        attempt_id = kwargs.get("attempt_id")
        question_id = data.get("question_id")
        answer = data.get("answer", "")

        with transaction.atomic():
            try:
                attempt = (
                    QuizAttempt.objects.select_for_update()
                    .select_related("contest_participation")
                    .get(id=attempt_id, user=request.profile)
                )
            except QuizAttempt.DoesNotExist:
                return JsonResponse({"error": "Attempt not found"}, status=404)

            if attempt.is_submitted:
                return JsonResponse(
                    {
                        "error": str(_("This attempt was already submitted.")),
                        "expired": True,
                    },
                    status=400,
                )

            # Capture once after locking; accepted answer timestamps must use
            # this same decision time even if subsequent database work is slow.
            captured_now = timezone.now()
            deadline = attempt.get_deadline()
            if deadline is not None and captured_now >= deadline:
                finalize_locked_attempt(attempt, now=captured_now)
                return JsonResponse(
                    {"error": "Time expired", "expired": True}, status=400
                )

            # Server-side time enforcement: contest time
            if attempt.contest_participation and not attempt.deadline_initialized:
                participation = attempt.contest_participation
                if participation.ended:
                    attempt.auto_submit()
                    return JsonResponse(
                        {"error": "Contest ended", "expired": True}, status=400
                    )
                time_remaining = participation.time_remaining
                if time_remaining is None or time_remaining.total_seconds() <= 0:
                    attempt.auto_submit()
                    return JsonResponse(
                        {"error": "Contest time ended", "expired": True}, status=400
                    )

            try:
                question = QuizQuestion.objects.get(id=question_id)
                if not QuizQuestionAssignment.objects.filter(
                    quiz=attempt.quiz, question=question
                ).exists():
                    return JsonResponse({"error": "Invalid question"}, status=400)
            except QuizQuestion.DoesNotExist:
                return JsonResponse({"error": "Question not found"}, status=404)

            if question.question_type == "TF":
                answer = _serialize_multiple_true_false_answer(question, answer)

            quiz_answer, created = QuizAnswer.objects.update_or_create(
                attempt=attempt,
                question=question,
                defaults={"answer": answer},
            )
            # auto_now on QuizAnswer would otherwise record a later write time.
            QuizAnswer.objects.filter(pk=quiz_answer.pk).update(
                answered_at=captured_now
            )

        return JsonResponse(
            {
                "success": True,
                "answer_id": quiz_answer.id,
                "saved_at": captured_now.isoformat(),
            }
        )


class QuizSubmit(LoginRequiredMixin, View):
    """Submit quiz (auto-grade, save answers).

    Server-side time enforcement:
    - Finalizes saved answers only if time has expired
    - Clears session on submission
    """

    def post(self, request, *args, **kwargs):
        with transaction.atomic():
            attempt = get_object_or_404(
                QuizAttempt.objects.select_for_update().select_related(
                    "contest_participation"
                ),
                pk=kwargs["attempt_id"],
                quiz__code=kwargs["code"],
                user=request.profile,
            )

            if attempt.is_submitted:
                messages.warning(request, _("This attempt was already submitted."))
                return redirect(
                    "quiz_result", code=attempt.quiz.code, attempt_id=attempt.id
                )

            time_expired = finalize_locked_attempt(attempt, request.POST)

        # Clear session attempt tracking
        session_key = f"quiz_attempt_{attempt.quiz.code}"
        if session_key in request.session:
            del request.session[session_key]

        if time_expired:
            messages.info(
                request,
                _("Time expired. Only previously saved answers were submitted."),
            )
        else:
            messages.success(request, _("Quiz submitted successfully!"))
        return redirect("quiz_result", code=attempt.quiz.code, attempt_id=attempt.id)

    def get(self, request, *args, **kwargs):
        return redirect(
            "quiz_take", code=kwargs["code"], attempt_id=kwargs["attempt_id"]
        )


# =============================================================================
# File Upload Security Constants
# =============================================================================

# Allowed file extensions for essay question attachments
ALLOWED_FILE_EXTENSIONS = {
    # Documents
    "pdf",
    "doc",
    "docx",
    "txt",
    "rtf",
    "odt",
    # Images
    "jpg",
    "jpeg",
    "png",
    "gif",
    "bmp",
    "webp",
    # Archives (for code submissions)
    "zip",
}

# Maximum file size in bytes (10 MB)
MAX_FILE_SIZE = 10 * 1024 * 1024


class QuizUploadFile(LoginRequiredMixin, View):
    """AJAX endpoint to upload file attachments for essay questions.

    Security features:
    - Whitelist allowed file extensions
    - Validate file size
    - Randomized filenames (via quiz_answer_file_path)
    - Server-side time enforcement
    - Only allows uploads for user's own attempts
    """

    def post(self, request, *args, **kwargs):
        attempt_id = kwargs.get("attempt_id")
        question_id = request.POST.get("question_id")
        uploaded_file = request.FILES.get("file")

        if not uploaded_file:
            return JsonResponse({"error": "No file provided"}, status=400)

        # Validate file extension (whitelist)
        original_filename = uploaded_file.name
        file_ext = (
            original_filename.rsplit(".", 1)[-1].lower()
            if "." in original_filename
            else ""
        )
        if file_ext not in ALLOWED_FILE_EXTENSIONS:
            return JsonResponse(
                {
                    "error": f"File type '.{file_ext}' is not allowed. Allowed types: {', '.join(sorted(ALLOWED_FILE_EXTENSIONS))}"
                },
                status=400,
            )

        # Validate file size
        if uploaded_file.size > MAX_FILE_SIZE:
            max_mb = MAX_FILE_SIZE / (1024 * 1024)
            return JsonResponse(
                {"error": f"File size exceeds maximum allowed ({max_mb:.0f} MB)"},
                status=400,
            )

        # Get the attempt
        try:
            attempt = QuizAttempt.objects.select_related("contest_participation").get(
                id=attempt_id, user=request.profile, is_submitted=False
            )
        except QuizAttempt.DoesNotExist:
            return JsonResponse({"error": "Attempt not found"}, status=404)

        # Server-side time enforcement
        if attempt.is_expired():
            attempt.auto_submit()
            return JsonResponse({"error": "Time expired", "expired": True}, status=400)

        if attempt.contest_participation and not attempt.deadline_initialized:
            participation = attempt.contest_participation
            if participation.ended:
                attempt.auto_submit()
                return JsonResponse(
                    {"error": "Contest ended", "expired": True}, status=400
                )
            time_remaining = participation.time_remaining
            if time_remaining is None or time_remaining.total_seconds() <= 0:
                attempt.auto_submit()
                return JsonResponse(
                    {"error": "Contest time ended", "expired": True}, status=400
                )

        # Validate question exists and is essay type
        try:
            question = QuizQuestion.objects.get(id=question_id)
            if question.question_type != "ES":
                return JsonResponse(
                    {"error": "File uploads only allowed for essay questions"},
                    status=400,
                )
            if not QuizQuestionAssignment.objects.filter(
                quiz=attempt.quiz, question=question
            ).exists():
                return JsonResponse({"error": "Invalid question"}, status=400)
        except QuizQuestion.DoesNotExist:
            return JsonResponse({"error": "Question not found"}, status=404)

        # Transfer to storage without holding the attempt lock, then recheck the
        # deadline before publishing the attachment. Reject and remove staged data
        # if the upload finished too late or finalization won the race.
        staged = QuizAnswerFile(answer=QuizAnswer(attempt=attempt, question=question))
        staged.file.save(original_filename, uploaded_file, save=False)
        attached = False
        try:
            with transaction.atomic():
                attempt = QuizAttempt.objects.select_for_update().get(
                    id=attempt.id, user=request.profile
                )
                if attempt.is_submitted or attempt.is_expired():
                    if not attempt.is_submitted:
                        finalize_locked_attempt(attempt)
                    return JsonResponse(
                        {"error": str(_("Time expired")), "expired": True}, status=400
                    )
                answer, created = QuizAnswer.objects.get_or_create(
                    attempt=attempt, question=question, defaults={"answer": ""}
                )
                file_obj = QuizAnswerFile.objects.create(
                    answer=answer,
                    file=staged.file.name,
                    original_filename=original_filename,
                )
            attached = True
        except QuizAttempt.DoesNotExist:
            return JsonResponse({"error": "Attempt not found"}, status=404)
        finally:
            if not attached:
                staged.file.delete(save=False)

        return JsonResponse(
            {
                "success": True,
                "file_id": file_obj.id,
                "filename": file_obj.original_filename,
                "size": file_obj.get_file_size(),
                "url": file_obj.file.url if file_obj.file else None,
                "extension": file_obj.get_file_extension(),
            }
        )


class QuizDeleteFile(LoginRequiredMixin, View):
    """AJAX endpoint to delete a file attachment."""

    def post(self, request, *args, **kwargs):
        file_id = kwargs.get("file_id")

        try:
            file_obj = QuizAnswerFile.objects.select_related("answer__attempt").get(
                id=file_id
            )
        except QuizAnswerFile.DoesNotExist:
            return JsonResponse({"error": "File not found"}, status=404)

        # Check ownership
        if file_obj.answer.attempt.user != request.profile:
            return JsonResponse({"error": "Permission denied"}, status=403)

        with transaction.atomic():
            attempt = get_object_or_404(
                QuizAttempt.objects.select_for_update(), pk=file_obj.answer.attempt_id
            )
            if attempt.is_submitted:
                return JsonResponse(
                    {"error": str(_("Cannot delete files from submitted attempts"))},
                    status=400,
                )
            if attempt.is_expired():
                finalize_locked_attempt(attempt)
                return JsonResponse(
                    {"error": str(_("Time expired")), "expired": True}, status=400
                )
            file_obj.delete()
            transaction.on_commit(lambda: file_obj.file.delete(save=False), robust=True)

        return JsonResponse({"success": True})


class QuizResultBase(LoginRequiredMixin, TitleMixin, DetailView):
    model = QuizAttempt
    template_name = "quiz/result.html"
    context_object_name = "attempt"
    pk_url_kwarg = "attempt_id"

    def get_title(self):
        return _("Results: %s") % self.object.quiz.title

    def get(self, request, *args, **kwargs):
        self.object = attempt = self.get_object()
        if not attempt.is_submitted:
            if attempt.user_id != request.profile.id:
                raise Http404()
            if attempt.lesson_quiz_id:
                lesson = attempt.lesson_quiz.lesson
                return redirect(
                    "lesson_quiz_take",
                    slug=lesson.course.slug,
                    lesson_id=lesson.id,
                    code=attempt.quiz.code,
                    attempt_id=attempt.id,
                )
            return redirect("quiz_take", code=attempt.quiz.code, attempt_id=attempt.id)
        return self.render_to_response(self.get_context_data(object=attempt))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        attempt = self.object
        remaining_answers = {
            answer.question_id: answer
            for answer in QuizAnswer.objects.filter(attempt=attempt)
            .select_related("question")
            .prefetch_related("files")
            .order_by("question_id")
        }
        assignments = attempt.get_question_assignments()
        answers = []
        for number, assignment in enumerate(assignments, start=1):
            answer = remaining_answers.pop(assignment.question_id, None)
            if answer is not None:
                answer._max_points = assignment.points
                answer.result_question_number = number
                answers.append(answer)

        # Keep historical answers visible if their question was removed from the quiz.
        for number, answer in enumerate(
            remaining_answers.values(), start=len(assignments) + 1
        ):
            answer._max_points = 1.0
            answer.result_question_number = number
            answers.append(answer)

        context["answers"] = answers
        context["percentage"] = (
            round((attempt.score or 0) / attempt.max_score * 100, 1)
            if attempt.max_score and attempt.max_score > 0
            else 0
        )
        return context


class QuizResult(QuizResultBase):
    """View standalone or contest quiz results after submission."""

    def get_object(self, queryset=None):
        attempt = get_object_or_404(
            QuizAttempt.objects.select_related(
                "quiz",
                "user",
                "contest_participation__contest",
                "lesson_quiz__lesson__course",
            ),
            pk=self.kwargs["attempt_id"],
            quiz__code=self.kwargs["code"],
        )

        quiz = attempt.quiz

        # Check quiz accessibility (respects contest mode toggle)
        in_contest = getattr(self.request, "in_contest", False)
        can_access_attempt = attempt.is_accessible_by(self.request.user)
        if not quiz.is_accessible_by(self.request.user, in_contest) and not (
            attempt.contest_participation_id and can_access_attempt
        ):
            raise Http404(_("Quiz not found."))

        # Cache is_editor to avoid repeated DB queries in get_context_data
        self._is_editor = quiz.can_manage_attempts_by(self.request.user)
        if not can_access_attempt:
            raise PermissionDenied(_("You cannot view this result."))

        return attempt

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        attempt = self.object
        quiz = attempt.quiz
        is_editor = self._is_editor

        context["show_answers"] = is_editor or quiz.is_shown_answer
        context["show_correctness"] = is_editor or quiz.is_shown_correctness
        context["can_edit"] = is_editor

        # Check if results should be hidden in contest or lesson context
        is_result_hidden = False
        if attempt.contest_participation_id:
            cp = ContestProblem.objects.filter(
                contest=attempt.contest_participation.contest, quiz=quiz
            ).first()
            if cp:
                is_result_hidden = quiz.should_hide_result(
                    self.request.user, contest_problem=cp
                )
        elif attempt.lesson_quiz_id:
            is_result_hidden = quiz.should_hide_result(
                self.request.user, lesson_quiz=attempt.lesson_quiz
            )
        context["is_result_hidden"] = is_result_hidden

        context["can_retake"] = self._can_retake(attempt)
        context["detail_url"] = reverse("quiz_detail", kwargs={"code": quiz.code})
        context["start_url"] = reverse("quiz_start", kwargs={"code": quiz.code})

        return context

    def _can_retake(self, attempt):
        if attempt.user_id != self.request.profile.id or attempt.lesson_quiz_id:
            return False

        participation, contest_quiz = get_active_contest_quiz(
            self.request, attempt.quiz
        )
        participation_id = participation.id if participation else None
        if attempt.contest_participation_id != participation_id:
            return False

        attempts = get_student_quiz_attempts(
            self.request.profile, attempt.quiz, participation
        )
        if attempts.filter(is_submitted=False).exists():
            return False
        if participation is None:
            return True

        remaining = participation.time_remaining
        return (
            participation.contest.can_join
            and remaining is not None
            and remaining.total_seconds() > 0
            and (
                contest_quiz.max_submissions <= 0
                or attempts.filter(is_submitted=True).count()
                < contest_quiz.max_submissions
            )
        )


class QuizAttemptHistory(LoginRequiredMixin, TitleMixin, ListView):
    model = QuizAttempt
    template_name = "quiz/attempt_list.html"
    context_object_name = "attempts"
    paginate_by = 20

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        results_hidden = self.get_results_hidden()
        context["is_result_hidden"] = results_hidden
        context["best_attempt"] = (
            self.object_list.filter(is_submitted=True, score__isnull=False)
            .order_by("-score", "-pk")
            .values("score", "max_score")
            .first()
            if not results_hidden
            else None
        )
        context.update(paginate_query_context(self.request))
        return context


class QuizAttemptList(QuizAttemptHistory):
    """View standalone or current contest attempts for a quiz."""

    def get_quiz(self):
        if not hasattr(self, "_quiz"):
            self._quiz = get_object_or_404(Quiz, code=self.kwargs["code"])
        return self._quiz

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        quiz = self.get_quiz()
        in_contest = getattr(request, "in_contest", False)
        if not quiz.is_accessible_by(request.user, in_contest):
            raise Http404(_("Quiz not found."))
        return super().dispatch(request, *args, **kwargs)

    def get_target_profile(self):
        if not hasattr(self, "_target_profile"):
            profile = self.request.profile
            username = self.request.GET.get("user")
            if (
                username
                and username != profile.username
                and self.get_quiz().can_manage_attempts_by(self.request.user)
            ):
                profile = (
                    Profile.objects.select_related("user", "current_contest")
                    .filter(user__username=username)
                    .first()
                    or profile
                )
            self._target_profile = profile
        return self._target_profile

    def get_title(self):
        target_profile = self.get_target_profile()
        if target_profile != self.request.profile:
            return _("Attempts by %(user)s: %(quiz)s") % {
                "user": target_profile.user.username,
                "quiz": self.get_quiz().title,
            }
        return _("My Attempts: %s") % self.get_quiz().title

    @cached_property
    def contest_context(self):
        return get_active_contest_quiz(self.request, self.get_quiz())

    def get_queryset(self):
        quiz = self.get_quiz()
        profile = self.get_target_profile()
        participation, _ = self.contest_context
        if participation is not None and profile != self.request.profile:
            target_participation = profile.current_contest
            if (
                target_participation is None
                or target_participation.spectate
                or target_participation.contest_id != participation.contest_id
            ):
                return QuizAttempt.objects.none()
            participation = target_participation

        return get_student_quiz_attempts(profile, quiz, participation).order_by(
            "-start_time", "-pk"
        )

    def get_results_hidden(self):
        _, contest_quiz = self.contest_context
        return self.get_quiz().should_hide_result(
            self.request.user, contest_problem=contest_quiz
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        quiz = self.get_quiz()
        target_profile = self.get_target_profile()
        participation = self.contest_context[0]
        context["quiz"] = quiz
        context["can_edit"] = quiz.is_editable_by(self.request.user)
        context["target_profile"] = target_profile
        context["viewing_other_user"] = target_profile != self.request.profile
        if participation is not None:
            context["attempt_scope"] = _("Contest — %(name)s") % {
                "name": participation.contest.name
            }
        return context


# =============================================================================
# Grading Views (Teachers/TAs only)
# =============================================================================


def _filter_grading_status(queryset, status):
    if status not in ("needs_grading", "graded"):
        return queryset
    pending = Exists(
        QuizAnswer.objects.filter(
            attempt_id=OuterRef("pk"),
            question__question_type="ES",
            graded_at__isnull=True,
        )
    )
    return queryset.filter(pending if status == "needs_grading" else ~pending)


def _grading_queue_query(request, *, quiz_scoped=False, include_origin=False):
    keys = ("user", "status") if quiz_scoped else ("quiz", "user", "status")
    query = {key: request.GET[key] for key in keys if request.GET.get(key)}
    if quiz_scoped and include_origin:
        query["from_quiz"] = "1"
    return urlencode(query)


class GradingDashboard(
    LoginRequiredMixin,
    QuizEditorMixin,
    PendingGradingCountMixin,
    DiggPaginatorMixin,
    TitleMixin,
    ListView,
):
    """List all submitted attempts for grading.

    In contest mode: Shows only attempts from quizzes in the current contest.
    """

    model = QuizAttempt
    template_name = "quiz/grading/dashboard.html"
    context_object_name = "attempts"
    title = gettext_lazy("Grading Dashboard")
    paginate_by = 50

    @property
    def in_contest(self):
        """Check if user is currently in a contest"""
        return (
            self.request.user.is_authenticated
            and self.request.profile.current_contest is not None
            and self.request.in_contest
        )

    def get_queryset(self):
        # Get all submitted attempts
        queryset = (
            QuizAttempt.objects.filter(
                is_submitted=True,
            )
            .select_related("quiz", "user__user")
            .order_by("-end_time")
        )

        # In contest mode, filter to attempts taken during this contest
        if self.in_contest:
            participation = self.request.profile.current_contest
            # Filter by contest_participation to only show attempts taken during this contest
            queryset = queryset.filter(
                contest_participation__contest=participation.contest
            )

            # Still apply permission checks: only show attempts for quizzes user can edit
            if not self.request.user.is_superuser:
                profile = self.request.profile
                queryset = queryset.filter(
                    Q(quiz__authors=profile) | Q(quiz__curators=profile)
                ).distinct()
        elif not self.request.user.is_superuser:
            # If not superuser, only show attempts for quizzes user can edit
            profile = self.request.profile
            queryset = queryset.filter(
                Q(quiz__authors=profile) | Q(quiz__curators=profile)
            ).distinct()

        # Filter by quiz if specified
        quiz_code = self.request.GET.get("quiz", "")
        if quiz_code:
            queryset = queryset.filter(quiz__code=quiz_code)

        # Filter by user if specified (accepts both username and user ID)
        user_param = self.request.GET.get("user", "")
        if user_param:
            if user_param.isdigit():
                queryset = queryset.filter(user__id=int(user_param))
            else:
                queryset = queryset.filter(user__user__username=user_param)

        return _filter_grading_status(queryset, self.request.GET.get("status"))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["in_contest"] = self.in_contest

        # Get list of quizzes for filter dropdown
        if self.in_contest:
            # In contest mode, only show quizzes from the current contest that user can edit
            participation = self.request.profile.current_contest
            contest_quiz_ids = participation.contest.contest_problems.filter(
                quiz__isnull=False
            ).values_list("quiz_id", flat=True)
            quizzes = Quiz.objects.filter(id__in=contest_quiz_ids)
            # Still apply permission checks
            if not self.request.user.is_superuser:
                profile = self.request.profile
                quizzes = quizzes.filter(
                    Q(authors=profile) | Q(curators=profile)
                ).distinct()
            context["quizzes"] = quizzes
            context["current_contest"] = participation.contest
        elif self.request.user.is_superuser:
            context["quizzes"] = Quiz.objects.all()
        else:
            profile = self.request.profile
            context["quizzes"] = Quiz.objects.filter(
                Q(authors=profile) | Q(curators=profile)
            ).distinct()
        context["selected_quiz"] = self.request.GET.get("quiz", "")
        context["selected_status"] = self.request.GET.get("status", "")

        # Get selected user info (handle both ID and username)
        user_param = self.request.GET.get("user", "")
        context["selected_user"] = ""
        context["selected_user_id"] = ""
        if user_param:
            try:
                if user_param.isdigit():
                    profile = Profile.objects.select_related("user").get(
                        id=int(user_param)
                    )
                else:
                    profile = Profile.objects.select_related("user").get(
                        user__username=user_param
                    )
                context["selected_user"] = profile.user.username
                context["selected_user_id"] = profile.id
            except Profile.DoesNotExist:
                pass

        # Compute has_ungraded_essays in ONE batched query instead of one
        # .exists() per attempt (which was an N+1). Collect the ids of attempts
        # on this page that still have an ungraded essay answer, then flag each.
        page_attempts = list(context["attempts"])
        ungraded_attempt_ids = set(
            QuizAnswer.objects.filter(
                attempt_id__in=[a.id for a in page_attempts],
                question__question_type="ES",
                graded_at__isnull=True,
            ).values_list("attempt_id", flat=True)
        )
        for attempt in page_attempts:
            attempt.has_ungraded_essays = attempt.id in ungraded_attempt_ids

        context["page_type"] = "grading"
        context["grading_queue_query"] = _grading_queue_query(self.request)

        # Add pagination context for query parameter pagination
        context.update(paginate_query_context(self.request, preserve_user=True))

        return context


class AttemptGrade(LoginRequiredMixin, QuizEditorMixin, TitleMixin, DetailView):
    """Grade individual attempt (view all answers, assign points, feedback)."""

    model = QuizAttempt
    template_name = "quiz/grading/grade.html"
    context_object_name = "attempt"
    pk_url_kwarg = "attempt_id"

    def get_title(self):
        return _("Grade Attempt")

    def get_object(self, queryset=None):
        attempt = get_object_or_404(QuizAttempt, pk=self.kwargs["attempt_id"])
        if not attempt.quiz.can_manage_attempts_by(self.request.user):
            raise PermissionDenied(_("You cannot grade this quiz."))
        return attempt

    @property
    def from_quiz(self):
        return self.request.GET.get("from_quiz") == "1"

    def get_queue_url(self, attempt, *, retry=False):
        if retry:
            url = reverse("attempt_grade", args=[attempt.pk])
        elif self.from_quiz:
            url = reverse("quiz_grade_tab", args=[attempt.quiz.code])
        else:
            url = reverse("grading_dashboard")
        query = _grading_queue_query(
            self.request, quiz_scoped=self.from_quiz, include_origin=retry
        )
        return f"{url}?{query}" if query else url

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["answers"] = (
            QuizAnswer.objects.filter(attempt=self.object)
            .select_related("question")
            .prefetch_related("files")
            .order_by("question__id")
        )
        return context

    def post(self, request, *args, **kwargs):
        attempt = self.get_object()

        # Collect answer IDs that need updating
        answers_to_update = {}

        for key, value in request.POST.items():
            if key.startswith("points_"):
                answer_id = key.split("_")[1]
                if answer_id not in answers_to_update:
                    answers_to_update[answer_id] = {}
                answers_to_update[answer_id]["points"] = value
            elif key.startswith("feedback_"):
                answer_id = key.split("_")[1]
                if answer_id not in answers_to_update:
                    answers_to_update[answer_id] = {}
                answers_to_update[answer_id]["feedback"] = value
            elif key.startswith("partial_"):
                answer_id = key.split("_")[1]
                if answer_id not in answers_to_update:
                    answers_to_update[answer_id] = {}
                answers_to_update[answer_id]["partial_credit"] = value

        if any(not answer_id.isdigit() for answer_id in answers_to_update):
            messages.error(request, _("Invalid answer identifier."))
            return redirect(self.get_queue_url(attempt, retry=True))

        answers = {
            str(answer.id): answer
            for answer in QuizAnswer.objects.filter(
                id__in=answers_to_update, attempt=attempt
            ).select_related("question")
        }
        assignment_points = dict(
            QuizQuestionAssignment.objects.filter(quiz=attempt.quiz).values_list(
                "question_id", "points"
            )
        )

        try:
            now = timezone.now()
            for answer_id, data in answers_to_update.items():
                answer = answers.get(answer_id)
                if answer is None or answer.question_id not in assignment_points:
                    raise ValueError
                grading_changed = answer.question.question_type != "TF"
                if "points" in data:
                    points = validate_manual_answer_points(
                        data["points"], assignment_points[answer.question_id]
                    )
                    grading_changed = apply_manual_answer_points(
                        answer, points, assignment_points[answer.question_id]
                    )
                if "feedback" in data:
                    answer.feedback = data["feedback"]
                if "partial_credit" in data and answer.question.question_type != "TF":
                    answer.partial_credit = (
                        validate_manual_answer_points(data["partial_credit"], 100)
                        / 100.0
                    )
                if grading_changed:
                    answer.graded_at = now
                    answer.graded_by = request.profile
        except ValueError:
            messages.error(
                request,
                _("Points must be a finite number between 0 and the question maximum."),
            )
            return redirect(self.get_queue_url(attempt, retry=True))

        with transaction.atomic():
            QuizAnswer.objects.bulk_update(
                answers.values(),
                [
                    "points",
                    "is_correct",
                    "feedback",
                    "partial_credit",
                    "graded_at",
                    "graded_by",
                ],
            )
            attempt.calculate_score(sync_contest=False)
        if attempt.is_submitted and attempt.contest_participation_id:
            sync_contest_quiz_result(attempt.contest_participation, attempt.id)
        messages.success(request, _("Grading saved successfully."))
        return redirect(self.get_queue_url(attempt))


class AnswerGrade(LoginRequiredMixin, QuizEditorMixin, View):
    """Grade single answer (AJAX endpoint)."""

    def post(self, request, *args, **kwargs):
        answer_id = kwargs.get("answer_id")

        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        try:
            answer = QuizAnswer.objects.select_related("attempt__quiz", "question").get(
                pk=answer_id
            )
        except QuizAnswer.DoesNotExist:
            return JsonResponse({"error": "Answer not found"}, status=404)

        if not answer.attempt.quiz.can_manage_attempts_by(request.user):
            return JsonResponse({"error": "Permission denied"}, status=403)

        try:
            max_points = (
                QuizQuestionAssignment.objects.filter(
                    quiz=answer.attempt.quiz, question_id=answer.question_id
                )
                .values_list("points", flat=True)
                .first()
            )
            if max_points is None:
                return JsonResponse(
                    {"error": _("Question is not assigned to this quiz.")}, status=400
                )
            points = validate_manual_answer_points(data.get("points", 0), max_points)

            with transaction.atomic():
                if apply_manual_answer_points(answer, points, max_points):
                    answer.graded_at = timezone.now()
                    answer.graded_by = request.profile
                answer.save(
                    update_fields=[
                        "points",
                        "is_correct",
                        "partial_credit",
                        "graded_at",
                        "graded_by",
                    ]
                )

                answer.attempt.calculate_score(sync_contest=False)

            if answer.attempt.is_submitted and answer.attempt.contest_participation_id:
                sync_contest_quiz_result(
                    answer.attempt.contest_participation, answer.attempt.id
                )

            return JsonResponse(
                {
                    "success": True,
                    "points": answer.points,
                    "graded_at": answer.graded_at.isoformat(),
                }
            )
        except ValueError:
            return JsonResponse(
                {
                    "error": _(
                        "Points must be a finite number between 0 and the question maximum."
                    )
                },
                status=400,
            )


# =============================================================================
# Statistics Views
# =============================================================================


class QuizStatistics(LoginRequiredMixin, QuizObjectEditorMixin, TitleMixin, DetailView):
    """View quiz statistics (score distribution, averages, etc.)."""

    model = Quiz
    template_name = "quiz/statistics.html"
    context_object_name = "quiz"
    slug_field = "code"
    slug_url_kwarg = "code"

    def get_title(self):
        return _("Statistics: %s") % self.object.title

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        quiz = self.object

        # Get submitted attempts
        attempts = QuizAttempt.objects.filter(quiz=quiz, is_submitted=True)

        score_stats = attempts.aggregate(
            total_attempts=Count("pk"),
            unique_users=Count("user", distinct=True),
            scored_attempts=Count("score"),
            avg_score=Avg("score"),
            max_score=Max("score"),
            std_score=StdDev("score"),
        )
        if score_stats.pop("scored_attempts") < 2:
            score_stats["std_score"] = None
        context.update(score_stats)

        context["distribution"] = []
        if score_stats["total_attempts"]:
            # Compare against each attempt's saved maximum without dividing or rounding.
            bucket_counts = attempts.filter(max_score__gt=0, score__lte=F("max_score"))
            bucket_counts = bucket_counts.alias(score_times_100=F("score") * 100)
            buckets = {}
            for lower in range(0, 100, 10):
                bounds = Q(score_times_100__gte=F("max_score") * lower)
                if lower < 90:
                    bounds &= Q(score_times_100__lt=F("max_score") * (lower + 10))
                buckets[f"bucket_{lower}"] = Count("pk", filter=bounds)
            counts = bucket_counts.aggregate(**buckets)
            if any(counts.values()):
                context["distribution"] = [
                    {
                        "range": f"{lower}-{lower + 10}%",
                        "count": counts[f"bucket_{lower}"],
                    }
                    for lower in range(0, 100, 10)
                ]

        # For tabs
        context["can_edit"] = True  # Already checked by QuizObjectEditorMixin

        return context


# =============================================================================
# Export Views
# =============================================================================


class QuizGradesExportCSV(LoginRequiredMixin, QuizObjectEditorMixin, View):
    """Export quiz grades to CSV file."""

    def get(self, request, *args, **kwargs):
        quiz = get_object_or_404(Quiz, code=kwargs["code"])

        if not quiz.can_manage_attempts_by(request.user):
            raise PermissionDenied(_("You cannot export this quiz's grades."))

        # Create the HttpResponse object with CSV header
        # Use UTF-8 with BOM for Excel compatibility with Vietnamese characters
        response = HttpResponse(content_type="text/csv; charset=utf-8-sig")
        response["Content-Disposition"] = (
            f'attachment; filename="{quiz.code}_grades.csv"'
        )

        # Write UTF-8 BOM for Excel to recognize encoding
        response.write("\ufeff")

        writer = csv.writer(response)

        # Get all questions in order
        assignments = QuizQuestionAssignment.objects.filter(quiz=quiz).order_by(
            "order", "id"
        )
        questions = [a.question for a in assignments]

        # Build header row
        header = [
            "Username",
            "Email",
            "Attempt #",
            "Start Time",
            "End Time",
            "Score",
            "Max Score",
            "Percentage",
        ]
        for i, q in enumerate(questions, 1):
            header.append(f"Q{i}: {q.title[:30]}")
            header.append(f"Q{i} Points")
        writer.writerow(header)

        # Get all submitted attempts
        attempts = (
            QuizAttempt.objects.filter(quiz=quiz, is_submitted=True)
            .select_related("user__user")
            .prefetch_related("answers__question")
            .order_by("user__user__username", "attempt_number")
        )

        for attempt in attempts:
            # Build answer lookup for this attempt
            answer_lookup = {a.question_id: a for a in attempt.answers.all()}

            row = [
                attempt.user.user.username,
                attempt.user.user.email,
                attempt.attempt_number,
                (
                    attempt.start_time.strftime("%Y-%m-%d %H:%M:%S")
                    if attempt.start_time
                    else ""
                ),
                (
                    attempt.end_time.strftime("%Y-%m-%d %H:%M:%S")
                    if attempt.end_time
                    else ""
                ),
                attempt.score or 0,
                attempt.max_score or 0,
                (
                    f"{(attempt.score / attempt.max_score * 100):.1f}%"
                    if attempt.max_score
                    else "0%"
                ),
            ]

            # Add answer data for each question
            for q in questions:
                answer = answer_lookup.get(q.id)
                if answer:
                    # Truncate long answers for CSV
                    answer_text = answer.answer or ""
                    if len(answer_text) > 100:
                        answer_text = answer_text[:100] + "..."
                    row.append(answer_text)
                    row.append(answer.points or 0)
                else:
                    row.append("")
                    row.append(0)

            writer.writerow(row)

        return response


def _count_quiz_options(answers, option_questions):
    choices = defaultdict(Counter)
    statements = defaultdict(Counter)
    option_ids = {
        question_id: {choice["id"] for choice in question.choices}
        for question_id, question in option_questions.items()
    }
    option_answers = answers.filter(question_id__in=option_questions).values_list(
        "question_id", "answer"
    )
    for question_id, answer in option_answers.iterator():
        question_type = option_questions[question_id].question_type
        valid_ids = option_ids[question_id]
        if question_type == "MC":
            if answer in valid_ids:
                choices[question_id][answer] += 1
            continue
        try:
            selected = json.loads(answer)
        except (TypeError, ValueError):
            continue
        if question_type == "MA" and isinstance(selected, list):
            choices[question_id].update(
                {
                    value
                    for value in selected
                    if isinstance(value, str) and value in valid_ids
                }
            )
        elif question_type == "TF" and isinstance(selected, dict):
            statements[question_id].update(
                (statement_id, value)
                for statement_id, value in selected.items()
                if statement_id in valid_ids and isinstance(value, bool)
            )
    return choices, statements


class QuizQuestionAnalysis(
    LoginRequiredMixin, QuizObjectEditorMixin, TitleMixin, DetailView
):
    """View per-question statistics and difficulty analysis."""

    model = Quiz
    template_name = "quiz/question_analysis.html"
    context_object_name = "quiz"
    slug_field = "code"
    slug_url_kwarg = "code"

    def get_title(self):
        return _("Question Analysis: %s") % self.object.title

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        quiz = self.object

        assignments = list(
            QuizQuestionAssignment.objects.filter(quiz=quiz)
            .select_related("question")
            .only(
                "points",
                "question__title",
                "question__question_type",
                "question__choices",
                "question__correct_answers",
            )
            .order_by("order", "id")
        )
        answers = QuizAnswer.objects.filter(
            question_id__in=[assignment.question_id for assignment in assignments],
            attempt__quiz=quiz,
            attempt__is_submitted=True,
        ).order_by()
        has_text = (
            Q(answer__regex=r"\S")
            & ~Q(question__question_type="MA", answer="[]")
            & ~Q(question__question_type="TF", answer="{}")
        )
        answered = has_text | (
            Q(question__question_type="ES")
            & Exists(QuizAnswerFile.objects.filter(answer_id=OuterRef("pk")))
        )
        pending = Q(question__question_type="ES", graded_at__isnull=True)
        graded = answered & ~pending
        totals = {
            row["question_id"]: row
            for row in answers.values("question_id").annotate(
                recorded=Count("pk"),
                responses=Count("pk", filter=answered),
                pending=Count("pk", filter=answered & pending),
                graded=Count("pk", filter=graded),
                correct=Count("pk", filter=graded & Q(is_correct=True)),
                average=Avg("points", filter=graded),
            )
        }

        option_questions = {
            assignment.question_id: assignment.question
            for assignment in assignments
            if assignment.question.question_type in ("MC", "MA", "TF")
            and assignment.question.choices
        }
        choices_by_question, statements_by_question = _count_quiz_options(
            answers, option_questions
        )
        question_stats = []
        for assignment in assignments:
            question = assignment.question
            totals_for_question = totals.get(question.id, {})
            recorded = totals_for_question.get("recorded", 0)
            responses = totals_for_question.get("responses", 0)
            graded_count = totals_for_question.get("graded", 0)
            correct = totals_for_question.get("correct", 0)
            key = (question.correct_answers or {}).get("answers")

            choice_distribution = []
            statement_distribution = []
            if question.id in option_questions and question.question_type in (
                "MC",
                "MA",
            ):
                correct_choices = key if isinstance(key, list) else [key]
                for choice in question.choices:
                    choice_id = choice["id"]
                    count = choices_by_question[question.id][choice_id]
                    choice_distribution.append(
                        {
                            "id": choice_id,
                            "count": count,
                            "percentage": count / responses * 100 if responses else 0,
                            "is_correct": choice_id in correct_choices,
                        }
                    )
            elif question.id in option_questions and question.question_type == "TF":
                key = key if isinstance(key, dict) else {}
                for statement in question.choices:
                    statement_id = statement["id"]
                    counts = statements_by_question[question.id]
                    true_count = counts[statement_id, True]
                    false_count = counts[statement_id, False]
                    statement_distribution.append(
                        {
                            "id": statement_id,
                            "text": statement["text"],
                            "true_count": true_count,
                            "false_count": false_count,
                            "unanswered_count": recorded - true_count - false_count,
                            "correct_answer": key.get(statement_id),
                        }
                    )

            question_stats.append(
                {
                    "question": question,
                    "max_points": assignment.points,
                    "total_answers": responses,
                    "skipped": recorded - responses,
                    "pending": totals_for_question.get("pending", 0),
                    "correct_answers": correct if graded_count else None,
                    "correct_rate": (
                        correct / graded_count * 100 if graded_count else None
                    ),
                    "avg_points": totals_for_question.get("average"),
                    "choice_distribution": choice_distribution,
                    "multiple_true_false_distribution": statement_distribution,
                }
            )

        context["question_stats"] = question_stats
        context["total_questions"] = len(question_stats)

        # For tabs
        context["can_edit"] = True  # Already checked by QuizObjectEditorMixin

        return context


class ContestQuizAttemptsAjax(View):
    """AJAX view to show quiz attempts for a user in a contest (for ranking popup)."""

    def get(self, request, contest, participation_id, quiz_id):
        contest_obj = get_object_or_404(Contest, key=contest)
        if not contest_obj.can_see_own_scoreboard(request.user):
            raise Http404()
        if not contest_obj.is_accessible_by(request.user):
            raise Http404()

        contest_problem = get_object_or_404(
            ContestProblem.objects.select_related("quiz"),
            contest=contest_obj,
            quiz_id=quiz_id,
        )
        participation = get_object_or_404(
            ContestParticipation, id=participation_id, contest=contest_obj
        )
        quiz = contest_problem.quiz

        # Get all submitted attempts for this quiz in this contest participation
        attempts = list(
            QuizAttempt.objects.filter(
                user=participation.user,
                quiz=quiz,
                contest_participation=participation,
                is_submitted=True,
            )
            .select_related("quiz", "contest_participation__contest")
            .order_by("-end_time")
        )

        # Calculate best score
        best_attempt = max(
            attempts, key=lambda attempt: attempt.score or 0, default=None
        )
        can_view_results = bool(attempts) and attempts[0].is_accessible_by(request.user)

        # Check if results should be hidden
        is_result_hidden = (
            contest_problem.is_result_hidden
            and not contest_obj.can_manage_activity_by(request.user)
        )

        return render(
            request,
            "quiz/contest-attempts-ajax.html",
            {
                "contest": contest_obj,
                "participation": participation,
                "profile": participation.user,
                "quiz": quiz,
                "attempts": attempts,
                "best_attempt": best_attempt,
                "is_result_hidden": is_result_hidden,
                "can_view_results": can_view_results,
            },
        )


class QuizGradingTab(
    LoginRequiredMixin,
    QuizObjectEditorMixin,
    PendingGradingCountMixin,
    DiggPaginatorMixin,
    TitleMixin,
    ListView,
):
    """Grade attempts for a specific quiz (filtered dashboard view).

    Only visible to quiz authors/curators on the quiz detail page.
    Uses quiz sidebar for navigation.
    """

    model = QuizAttempt
    template_name = "quiz/grading/dashboard.html"
    context_object_name = "attempts"
    paginate_by = 50

    def get_object(self):
        """Get the quiz from URL - required by QuizObjectEditorMixin."""
        if not hasattr(self, "_quiz"):
            self._quiz = get_object_or_404(Quiz, code=self.kwargs["code"])
        return self._quiz

    def get_title(self):
        return _("Grade: %s") % self.get_object().title

    def get_queryset(self):
        quiz = self.get_object()

        # Get all submitted attempts for this quiz
        queryset = (
            QuizAttempt.objects.filter(
                quiz=quiz,
                is_submitted=True,
            )
            .select_related("quiz", "user__user")
            .order_by("-end_time")
        )

        # Filter by user if specified (accepts both username and user ID)
        user_param = self.request.GET.get("user", "")
        if user_param:
            if user_param.isdigit():
                queryset = queryset.filter(user__id=int(user_param))
            else:
                queryset = queryset.filter(user__user__username=user_param)

        return _filter_grading_status(queryset, self.request.GET.get("status"))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        quiz = self.get_object()

        context["quiz"] = quiz
        context["can_edit"] = True  # Already verified by mixin

        # Selected filter values
        context["selected_status"] = self.request.GET.get("status", "")

        # Get selected user info (handle both ID and username)
        user_param = self.request.GET.get("user", "")
        context["selected_user"] = ""
        context["selected_user_id"] = ""
        if user_param:
            try:
                if user_param.isdigit():
                    profile = Profile.objects.select_related("user").get(
                        id=int(user_param)
                    )
                else:
                    profile = Profile.objects.select_related("user").get(
                        user__username=user_param
                    )
                context["selected_user"] = profile.user.username
                context["selected_user_id"] = profile.id
            except Profile.DoesNotExist:
                pass

        # Compute has_ungraded_essays in ONE batched query instead of one
        # .exists() per attempt (which was an N+1). Collect the ids of attempts
        # on this page that still have an ungraded essay answer, then flag each.
        page_attempts = list(context["attempts"])
        ungraded_attempt_ids = set(
            QuizAnswer.objects.filter(
                attempt_id__in=[a.id for a in page_attempts],
                question__question_type="ES",
                graded_at__isnull=True,
            ).values_list("attempt_id", flat=True)
        )
        for attempt in page_attempts:
            attempt.has_ungraded_essays = attempt.id in ungraded_attempt_ids

        context["page_type"] = "grade"
        context["quiz_scoped"] = True
        context["grading_queue_query"] = _grading_queue_query(
            self.request, quiz_scoped=True, include_origin=True
        )

        # Add pagination context for query parameter pagination
        context.update(paginate_query_context(self.request, preserve_user=True))

        return context


# =============================================================================
# Lesson-Scoped Quiz Views
# =============================================================================


class LessonQuizMixin:
    """Mixin for lesson-scoped quiz views.

    Resolves course, lesson, and lesson_quiz from URL kwargs.
    Validates user enrollment in the course.
    Provides lesson context to templates and URL helpers.
    """

    def get_course(self):
        if not hasattr(self, "_course"):
            self._course = get_object_or_404(Course, slug=self.kwargs["slug"])
        return self._course

    def get_lesson(self):
        if not hasattr(self, "_lesson"):
            self._lesson = get_object_or_404(
                CourseLesson,
                id=self.kwargs["lesson_id"],
                course=self.get_course(),
            )
        return self._lesson

    def get_lesson_quiz(self):
        if not hasattr(self, "_lesson_quiz"):
            self._lesson_quiz = get_object_or_404(
                CourseLessonQuiz,
                lesson=self.get_lesson(),
                quiz__code=self.kwargs["code"],
                **(
                    {}
                    if getattr(self, "_recovering_attempt", False)
                    or Course.is_editable_by(self.get_course(), self.request.profile)
                    else {"is_visible": True}
                ),
            )
        return self._lesson_quiz

    def check_enrollment(self, user):
        if not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return Course.is_accessible_by(self.get_course(), user.profile)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            if getattr(self, "json_endpoint", False):
                return JsonResponse(
                    {"error": str(_("Authentication required."))}, status=401
                )
            return redirect_to_login(request.get_full_path())
        if not self.check_enrollment(request.user):
            raise Http404()
        attempt_id = kwargs.get("attempt_id")
        self._recovering_attempt = (
            bool(attempt_id)
            and QuizAttempt.objects.filter(
                pk=attempt_id,
                user=request.profile,
                is_submitted=False,
                lesson_quiz__lesson=self.get_lesson(),
                quiz__code=kwargs["code"],
            ).exists()
        )
        try:
            require_lesson_access(self.get_lesson(), request.user)
        except (PermissionDenied, Http404):
            # Preserve recoverable work if a teacher unpublishes or locks a lesson.
            if not self._recovering_attempt:
                raise
        self.get_lesson_quiz()
        return super().dispatch(request, *args, **kwargs)

    def get_lesson_url_kwargs(self, **extra):
        return {
            "slug": self.get_course().slug,
            "lesson_id": self.get_lesson().id,
            "code": self.get_lesson_quiz().quiz.code,
            **extra,
        }

    def get_lesson_quiz_urls(self, attempt_id=None):
        """Build URL dict for templates to use in both standalone and lesson contexts."""
        kw = self.get_lesson_url_kwargs()
        urls = {
            "detail_url": reverse("lesson_quiz_detail", kwargs=kw),
            "start_url": reverse("lesson_quiz_start", kwargs=kw),
            "attempts_url": reverse("lesson_quiz_attempt_list", kwargs=kw),
            "back_url": reverse(
                "course_lesson_detail",
                args=(self.get_course().slug, self.get_lesson().id),
            ),
        }
        if attempt_id:
            akw = {**kw, "attempt_id": attempt_id}
            urls.update(
                {
                    "take_url": reverse("lesson_quiz_take", kwargs=akw),
                    "save_url": reverse("lesson_quiz_save_answer", kwargs=akw),
                    "upload_url": reverse("lesson_quiz_upload_file", kwargs=akw),
                    "submit_url": reverse("lesson_quiz_submit", kwargs=akw),
                    "result_url": reverse("lesson_quiz_result", kwargs=akw),
                }
            )
        return urls

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["course"] = self.get_course()
        context["lesson"] = self.get_lesson()
        context["lesson_quiz"] = self.get_lesson_quiz()
        context["in_lesson_context"] = True
        return context

    def validate_attempt_context(self, attempt):
        """Validate that the attempt belongs to this lesson context."""
        lesson_quiz = self.get_lesson_quiz()
        if attempt.lesson_quiz_id != lesson_quiz.id:
            raise Http404(_("This attempt does not belong to this lesson."))


class LessonQuizDetail(LessonQuizMixin, TitleMixin, DetailView):
    """Quiz detail page in lesson context."""

    model = Quiz
    template_name = "quiz/detail.html"
    slug_field = "code"
    slug_url_kwarg = "code"
    context_object_name = "quiz"

    def get_object(self, queryset=None):
        return self.get_lesson_quiz().quiz

    def get_title(self):
        return self.object.title

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        quiz = self.object
        lesson_quiz = self.get_lesson_quiz()

        context["can_edit"] = quiz.is_editable_by(self.request.user)
        context["question_count"] = quiz.get_question_count()
        context["total_points"] = quiz.get_total_points()
        context["quiz_questions"] = quiz.get_questions()
        context.update(self.get_lesson_quiz_urls())

        if self.request.user.is_authenticated:
            profile = self.request.profile

            # Only show lesson-scoped attempts
            context["user_attempts"] = QuizAttempt.objects.filter(
                user=profile, quiz=quiz, lesson_quiz=lesson_quiz
            ).order_by("-start_time")[:10]

            best_attempt = (
                QuizAttempt.objects.filter(
                    user=profile,
                    quiz=quiz,
                    lesson_quiz=lesson_quiz,
                    is_submitted=True,
                )
                .order_by("-score")
                .first()
            )
            context["best_score"] = best_attempt.score if best_attempt else None

            lesson_attempt_count = QuizAttempt.objects.filter(
                user=profile,
                quiz=quiz,
                lesson_quiz=lesson_quiz,
                is_submitted=True,
            ).count()
            context["attempts_count"] = lesson_attempt_count

            in_progress = QuizAttempt.objects.filter(
                user=profile,
                quiz=quiz,
                lesson_quiz=lesson_quiz,
                is_submitted=False,
            ).first()
            context["in_progress_attempt"] = in_progress
            if in_progress:
                context["continue_url"] = reverse(
                    "lesson_quiz_take",
                    kwargs=self.get_lesson_url_kwargs(attempt_id=in_progress.id),
                )

            if lesson_quiz.max_attempts > 0:
                context["submission_limit"] = lesson_quiz.max_attempts
                context["submissions_left"] = max(
                    lesson_quiz.max_attempts - lesson_attempt_count, 0
                )

        return context


class LessonQuizStart(LessonQuizMixin, LoginRequiredMixin, View):
    """Start a new quiz attempt in lesson context."""

    def post(self, request, *args, **kwargs):
        lesson_quiz = self.get_lesson_quiz()
        quiz = lesson_quiz.quiz
        profile = request.profile

        # Check max_attempts
        if not lesson_quiz.can_attempt(request.user):
            if lesson_quiz.max_attempts > 0:
                current_attempts = lesson_quiz.get_attempts_count(request.user)
                if current_attempts >= lesson_quiz.max_attempts:
                    messages.error(
                        request,
                        _(
                            "You have reached the maximum number of attempts (%d) for this quiz."
                        )
                        % lesson_quiz.max_attempts,
                    )
                    return redirect(
                        "lesson_quiz_detail",
                        **self.get_lesson_url_kwargs(),
                    )
            messages.error(request, _("You cannot attempt this quiz."))
            return redirect(
                "lesson_quiz_detail",
                **self.get_lesson_url_kwargs(),
            )

        # Check for in-progress attempt in this lesson context
        existing = QuizAttempt.objects.filter(
            user=profile,
            quiz=quiz,
            lesson_quiz=lesson_quiz,
            is_submitted=False,
        ).first()
        if existing:
            request.session[f"quiz_attempt_{quiz.code}"] = existing.id
            return redirect(
                "lesson_quiz_take",
                **self.get_lesson_url_kwargs(attempt_id=existing.id),
            )

        # Create new attempt with lesson context
        attempt = QuizAttempt.objects.create(
            user=profile,
            quiz=quiz,
            attempt_number=QuizAttempt.objects.filter(
                user=profile, quiz=quiz, lesson_quiz=lesson_quiz
            ).count()
            + 1,
            time_limit_minutes=quiz.time_limit or 0,
            lesson_quiz=lesson_quiz,
        )

        request.session[f"quiz_attempt_{quiz.code}"] = attempt.id
        return redirect(
            "lesson_quiz_take",
            **self.get_lesson_url_kwargs(attempt_id=attempt.id),
        )

    def get(self, request, *args, **kwargs):
        return redirect(
            "lesson_quiz_detail",
            **self.get_lesson_url_kwargs(),
        )


class LessonQuizTake(LessonQuizMixin, LoginRequiredMixin, TitleMixin, DetailView):
    """Take quiz in lesson context."""

    model = QuizAttempt
    template_name = "quiz/take.html"
    context_object_name = "attempt"
    pk_url_kwarg = "attempt_id"

    def get_title(self):
        return _("Taking: %s") % self.object.quiz.title

    def get_object(self, queryset=None):
        attempt = get_object_or_404(
            QuizAttempt,
            pk=self.kwargs["attempt_id"],
            quiz__code=self.kwargs["code"],
        )

        if attempt.user != self.request.profile:
            raise PermissionDenied(_("This is not your attempt."))

        self.validate_attempt_context(attempt)

        if attempt.is_submitted:
            return redirect(
                "lesson_quiz_result",
                **self.get_lesson_url_kwargs(attempt_id=attempt.id),
            )

        if attempt.is_expired():
            attempt.auto_submit()
            messages.info(
                self.request,
                _("Time has expired. Your quiz has been submitted automatically."),
            )
            return redirect(
                "lesson_quiz_result",
                **self.get_lesson_url_kwargs(attempt_id=attempt.id),
            )

        return attempt

    def get(self, request, *args, **kwargs):
        result = self.get_object()
        if isinstance(result, HttpResponseRedirect):
            return result
        self.object = result

        session_attempt_id = request.session.get(
            f"quiz_attempt_{self.object.quiz.code}"
        )
        if session_attempt_id and session_attempt_id != self.object.id:
            messages.warning(
                request, _("You already have another attempt in progress.")
            )

        request.session[f"quiz_attempt_{self.object.quiz.code}"] = self.object.id
        return self.render_to_response(self.get_context_data())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        attempt = self.object
        quiz = attempt.quiz

        context["quiz"] = quiz
        context.update(self.get_lesson_quiz_urls(attempt_id=attempt.id))

        assignments = attempt.get_question_assignments()
        context["questions"] = assignments
        context["question_count"] = len(assignments)
        answers = QuizAnswer.objects.filter(attempt=attempt).prefetch_related("files")
        context["answers"] = {a.question_id: a for a in answers}
        context["time_remaining"] = attempt.time_remaining()
        context["has_time_limit"] = attempt.get_deadline() is not None

        uploaded_files = {}
        for answer in answers:
            if answer.files.exists():
                uploaded_files[answer.question_id] = [
                    {
                        "id": f.id,
                        "filename": f.original_filename,
                        "size": f.get_file_size(),
                        "url": f.file.url if f.file else None,
                        "extension": f.get_file_extension(),
                    }
                    for f in answer.files.all()
                ]
        context["uploaded_files"] = uploaded_files

        return context


class LessonQuizSaveAnswer(LessonQuizMixin, LoginRequiredMixin, View):
    """AJAX save answer in lesson context."""

    json_endpoint = True

    def post(self, request, *args, **kwargs):
        # Validate the attempt belongs to this lesson
        try:
            attempt = QuizAttempt.objects.get(
                id=kwargs["attempt_id"],
                user=request.profile,
                is_submitted=False,
            )
        except QuizAttempt.DoesNotExist:
            return JsonResponse({"error": "Attempt not found"}, status=404)

        self.validate_attempt_context(attempt)

        # Delegate to the original save logic
        view = QuizSaveAnswer()
        view.request = request
        view.args = args
        view.kwargs = kwargs
        return view.post(request, *args, **kwargs)


class LessonQuizUploadFile(LessonQuizMixin, LoginRequiredMixin, View):
    """AJAX file upload in lesson context."""

    json_endpoint = True

    def post(self, request, *args, **kwargs):
        try:
            attempt = QuizAttempt.objects.get(
                id=kwargs["attempt_id"],
                user=request.profile,
                is_submitted=False,
            )
        except QuizAttempt.DoesNotExist:
            return JsonResponse({"error": "Attempt not found"}, status=404)

        self.validate_attempt_context(attempt)

        view = QuizUploadFile()
        view.request = request
        view.args = args
        view.kwargs = kwargs
        return view.post(request, *args, **kwargs)


class LessonQuizSubmit(LessonQuizMixin, LoginRequiredMixin, View):
    """Submit quiz in lesson context."""

    def post(self, request, *args, **kwargs):
        with transaction.atomic():
            attempt = get_object_or_404(
                QuizAttempt.objects.select_for_update().select_related(
                    "contest_participation"
                ),
                pk=kwargs["attempt_id"],
                quiz__code=kwargs["code"],
                user=request.profile,
            )

            self.validate_attempt_context(attempt)

            if attempt.is_submitted:
                messages.warning(request, _("This attempt was already submitted."))
                return redirect(
                    "lesson_quiz_result",
                    **self.get_lesson_url_kwargs(attempt_id=attempt.id),
                )

            time_expired = finalize_locked_attempt(attempt, request.POST)

        session_key = f"quiz_attempt_{attempt.quiz.code}"
        if session_key in request.session:
            del request.session[session_key]

        if time_expired:
            messages.info(
                request,
                _("Time expired. Only previously saved answers were submitted."),
            )
        else:
            messages.success(request, _("Quiz submitted successfully!"))

        return redirect(
            "lesson_quiz_result",
            **self.get_lesson_url_kwargs(attempt_id=attempt.id),
        )

    def get(self, request, *args, **kwargs):
        return redirect(
            "lesson_quiz_take",
            **self.get_lesson_url_kwargs(attempt_id=kwargs["attempt_id"]),
        )


class LessonQuizResult(LessonQuizMixin, QuizResultBase):
    """View quiz results in lesson context."""

    def get_object(self, queryset=None):
        attempt = get_object_or_404(
            QuizAttempt.objects.select_related(
                "quiz", "user", "lesson_quiz__lesson__course"
            ),
            pk=self.kwargs["attempt_id"],
            quiz__code=self.kwargs["code"],
        )

        self._is_editor = attempt.quiz.can_manage_attempts_by(self.request.user)
        if not attempt.is_accessible_by(self.request.user):
            raise PermissionDenied(_("You cannot view this result."))

        self.validate_attempt_context(attempt)
        return attempt

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        attempt = self.object
        quiz = attempt.quiz
        is_editor = self._is_editor
        is_reviewer = Course.is_editable_by(self.get_course(), self.request.profile)

        context.update(self.get_lesson_quiz_urls(attempt_id=attempt.id))

        context["show_answers"] = is_editor or is_reviewer or quiz.is_shown_answer
        context["show_correctness"] = (
            is_editor or is_reviewer or quiz.is_shown_correctness
        )
        context["can_edit"] = is_editor

        # Check if results should be hidden in lesson context
        lesson_quiz = self.get_lesson_quiz()
        context["is_result_hidden"] = quiz.should_hide_result(
            self.request.user, lesson_quiz=lesson_quiz
        )

        # Check if user can retake in this lesson context
        can_retake = (
            attempt.user == self.request.profile
            and lesson_quiz.can_attempt(self.request.user)
            and not QuizAttempt.objects.filter(
                quiz=quiz,
                user=self.request.profile,
                lesson_quiz=lesson_quiz,
                is_submitted=False,
            ).exists()
        )
        context["can_retake"] = can_retake

        return context


class LessonQuizAttemptList(LessonQuizMixin, QuizAttemptHistory):
    """View attempts for a quiz in its lesson context."""

    def get_title(self):
        return _("My Attempts: %s") % self.get_lesson_quiz().quiz.title

    def get_queryset(self):
        lesson_quiz = self.get_lesson_quiz()
        return QuizAttempt.objects.filter(
            quiz=lesson_quiz.quiz,
            user=self.request.profile,
            lesson_quiz=lesson_quiz,
        ).order_by("-start_time", "-pk")

    def get_results_hidden(self):
        lesson_quiz = self.get_lesson_quiz()
        return lesson_quiz.quiz.should_hide_result(
            self.request.user, lesson_quiz=lesson_quiz
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        quiz = self.get_lesson_quiz().quiz
        context["quiz"] = quiz
        context["can_edit"] = quiz.is_editable_by(self.request.user)
        context["target_profile"] = self.request.profile
        context["viewing_other_user"] = False
        context["attempt_scope"] = _("Lesson — %(name)s") % {
            "name": self.get_lesson().title
        }
        context.update(self.get_lesson_quiz_urls())

        return context
