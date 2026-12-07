from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User

from registration.models import RegistrationProfile

from judge.admin.comments import CommentAdmin
from judge.admin.contest import (
    ContestAdmin,
    ContestParticipationAdmin,
    ContestTagAdmin,
    ContestsSummaryAdmin,
)
from judge.admin.interface import (
    BlogPostAdmin,
    LicenseAdmin,
    LogEntryAdmin,
    NavigationBarAdmin,
)
from judge.admin.organization import (
    OrganizationAdmin,
    OrganizationRequestAdmin,
    OfficialSchoolAdmin,
    OrganizationApiKeyAdmin,
)
from judge.admin.problem import ProblemAdmin, ProblemPointsVoteAdmin
from judge.admin.profile import ProfileAdmin, RegistrationAdmin, UserAdmin
from judge.admin.runtime import JudgeAdmin, LanguageAdmin
from judge.admin.submission import SubmissionAdmin
from judge.admin.taxon import (
    ProblemGroupAdmin,
    ProblemTypeAdmin,
    OfficialContestCategoryAdmin,
    OfficialContestLocationAdmin,
)
from judge.admin.ticket import TicketAdmin
from judge.admin.course import (
    CourseAdmin,
    CourseLessonPrerequisiteAdmin,
    CourseLessonProgressAdmin,
)
from judge.admin.quiz import (
    QuizQuestionAdmin,
    QuizAdmin,
    CourseLessonQuizAdmin,
    QuizAttemptAdmin,
    QuizAnswerAdmin,
    QuizAnswerFileAdmin,
)
from judge.models import (
    BlogPost,
    Comment,
    CommentLock,
    Contest,
    ContestParticipation,
    ContestTag,
    Judge,
    Language,
    License,
    MiscConfig,
    NavigationBar,
    Organization,
    OfficialSchool,
    OrganizationApiKey,
    OrganizationRequest,
    Problem,
    ProblemGroup,
    ProblemPointsVote,
    ProblemType,
    Profile,
    Submission,
    Ticket,
    Course,
    CourseLessonPrerequisite,
    CourseLessonProgress,
    ContestsSummary,
    OfficialContestCategory,
    OfficialContestLocation,
    Quiz,
    QuizQuestion,
    CourseLessonQuiz,
    QuizAttempt,
    QuizAnswer,
    QuizAnswerFile,
)

admin.site.register(BlogPost, BlogPostAdmin)
admin.site.register(Comment, CommentAdmin)
admin.site.register(CommentLock)
admin.site.register(Contest, ContestAdmin)
admin.site.register(ContestParticipation, ContestParticipationAdmin)
admin.site.register(ContestTag, ContestTagAdmin)
admin.site.register(Judge, JudgeAdmin)
admin.site.register(Language, LanguageAdmin)
admin.site.register(License, LicenseAdmin)
admin.site.register(LogEntry, LogEntryAdmin)
admin.site.register(MiscConfig)
admin.site.register(NavigationBar, NavigationBarAdmin)
admin.site.register(Organization, OrganizationAdmin)
admin.site.register(OfficialSchool, OfficialSchoolAdmin)
admin.site.register(OrganizationApiKey, OrganizationApiKeyAdmin)
admin.site.register(OrganizationRequest, OrganizationRequestAdmin)
admin.site.register(Problem, ProblemAdmin)
admin.site.register(ProblemGroup, ProblemGroupAdmin)
admin.site.register(ProblemPointsVote, ProblemPointsVoteAdmin)
admin.site.register(ProblemType, ProblemTypeAdmin)
admin.site.register(Profile, ProfileAdmin)
admin.site.register(Submission, SubmissionAdmin)
admin.site.register(Ticket, TicketAdmin)
admin.site.register(Course, CourseAdmin)
admin.site.register(CourseLessonPrerequisite, CourseLessonPrerequisiteAdmin)
admin.site.register(CourseLessonProgress, CourseLessonProgressAdmin)
admin.site.unregister(User)
admin.site.register(User, UserAdmin)
admin.site.unregister(RegistrationProfile)
admin.site.register(RegistrationProfile, RegistrationAdmin)
admin.site.register(ContestsSummary, ContestsSummaryAdmin)
admin.site.register(OfficialContestCategory, OfficialContestCategoryAdmin)
admin.site.register(OfficialContestLocation, OfficialContestLocationAdmin)
admin.site.register(Quiz, QuizAdmin)
admin.site.register(QuizQuestion, QuizQuestionAdmin)
admin.site.register(CourseLessonQuiz, CourseLessonQuizAdmin)
admin.site.register(QuizAttempt, QuizAttemptAdmin)
admin.site.register(QuizAnswer, QuizAnswerAdmin)
admin.site.register(QuizAnswerFile, QuizAnswerFileAdmin)
