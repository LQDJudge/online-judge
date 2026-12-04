from django.db.models import F, Func, Q, TextField, Value
from django.db.models.functions import Collate
from django.db.models.lookups import IsNull

from judge.models import QuizQuestion, QuizQuestionAssignment


def question_bank_visible_questions(request):
    profile = request.profile
    # Discovery lists private questions only for authors and curators, even for admins.
    questions = QuizQuestion.objects.filter(
        Q(is_public=True) | Q(authors=profile) | Q(curators=profile)
    ).distinct()
    participation = profile.current_contest if request.in_contest else None
    if participation is not None:
        contest_quizzes = participation.contest.contest_problems.filter(
            quiz__isnull=False
        ).values("quiz_id")
        contest_questions = QuizQuestionAssignment.objects.filter(
            quiz_id__in=contest_quizzes
        ).values("question_id")
        questions = questions.filter(id__in=contest_questions)
    return questions


def choice_text_search(term):
    # JSON_SEARCH uses LIKE patterns. Escape literal wildcard/escape characters.
    pattern = "%" + term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
    match_path = Func(
        Collate(F("choices"), "utf8mb4_unicode_ci"),
        Value("one"),
        Collate(Value(pattern), "utf8mb4_unicode_ci"),
        Value("!"),
        Value("$[*].text"),
        function="JSON_SEARCH",
        output_field=TextField(),
    )
    # Searching the serialized array with icontains misses JSON-escaped Unicode.
    return Q(IsNull(match_path, False))
