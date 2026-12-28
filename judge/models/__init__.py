from reversion import revisions

from judge.models.background import Background
from judge.models.official_school import OfficialSchool
from judge.models.choices import (
    ACE_THEMES,
    TIMEZONE,
)
from judge.models.comment import (
    Comment,
    CommentLock,
    CommentModerationLog,
    CommentVote,
    get_comment_context_details,
    hide_comment_for_moderation,
    mute_comment_author,
)
from judge.models.contest import (
    Contest,
    ContestAIReport,
    ContestAIResult,
    ContestMoss,
    ContestParticipation,
    ContestProblem,
    ContestSubmission,
    ContestTag,
    Rating,
    ContestProblemClarification,
    ContestsSummary,
    OfficialContestCategory,
    OfficialContestLocation,
    OfficialContest,
)
from judge.models.interface import BlogPost, MiscConfig, NavigationBar, validate_regex
from judge.models.message import PrivateMessage, PrivateMessageThread
from judge.models.problem import (
    LanguageLimit,
    LanguageTemplate,
    License,
    Problem,
    ProblemGroup,
    ProblemTranslation,
    ProblemType,
    Solution,
    ProblemPointsVote,
)
from judge.models.problem_data import (
    CHECKERS,
    CSV_CHECKER_KEYS,
    ProblemData,
    ProblemTestCase,
    ProblemSignatureGrader,
    ProblemValidation,
    ProblemValidationResult,
    ProblemSolutionCode,
    problem_data_storage,
    problem_directory_file,
)
from judge.models.profile import (
    Organization,
    OrganizationRequest,
    Profile,
    Friend,
    OrganizationProfile,
    ProfileInfo,
    OrganizationModerationLog,
    ProfileModerationCase,
    UsernameModerationCase,
    DYNAMIC_EFFECT_CHOICES,
)
from judge.models.runtime import Judge, Language, RuntimeVersion
from judge.models.submission import (
    SUBMISSION_RESULT,
    Submission,
    SubmissionSource,
    SubmissionTestCase,
    BestSubmission,
)

from judge.models.ticket import Ticket, TicketMessage
from judge.models.pagevote import PageVote, PageVoteVoter
from judge.models.bookmark import BookMark
from judge.models.course import (
    Course,
    CourseRole,
    CourseLesson,
    CourseLessonProblem,
    CourseContest,
    CourseLessonPrerequisite,
    CourseLessonProgress,
)
from judge.models.recap import RecapEdition, RecapSnapshot
from judge.models.quiz import (
    QuizQuestion,
    QuizQuestionType,
    Quiz,
    QuizQuestionAssignment,
    CourseLessonQuiz,
    QuizAttempt,
    QuizAnswer,
    QuizAnswerFile,
    BestQuizAttempt,
)
from judge.models.notification import Notification, NotificationProfile
from judge.models.block import Block
from judge.models.email_change import EmailChangeRequest
from judge.models.problem_attachment import ProblemAttachment
from judge.models.problem_duplicate import (
    ProblemDuplicateCandidate,
    ProblemDuplicateMergeHistory,
    ProblemDuplicateReport,
    ProblemDuplicateReviewHistory,
)
from judge.models.public_request import PublicRequest
from judge.models.problem_review import (
    ProblemReviewRun,
    ProblemReviewSubmissionTag,
)
from judge.models.request_metric import RequestMetric
from judge.models.ai_usage import AIUsageLog
from judge.models.contest_review import (
    ContestReviewRun,
    ContestPublicRequest,
)

revisions.register(Profile, exclude=["points", "last_access", "ip", "rating"])
revisions.register(Problem, follow=["language_limits"])
revisions.register(LanguageLimit)
revisions.register(LanguageTemplate)
revisions.register(Contest, follow=["contest_problems"])
revisions.register(ContestProblem)
revisions.register(Organization)
revisions.register(BlogPost)
revisions.register(Solution)
revisions.register(Judge, fields=["name", "created", "auth_key", "description"])
revisions.register(Language)
revisions.register(
    Comment, fields=["author", "time", "page", "score", "body", "hidden", "parent"]
)
revisions.register(ProblemTranslation)
revisions.register(ProblemPointsVote)
revisions.register(ContestMoss)
revisions.register(ProblemData)
revisions.register(ProblemTestCase)
revisions.register(ProblemSolutionCode)
revisions.register(ContestParticipation)
revisions.register(Rating)
revisions.register(PageVoteVoter)
revisions.register(Course)
revisions.register(CourseRole)
revisions.register(Ticket)
revisions.register(TicketMessage)
revisions.register(QuizQuestion)
revisions.register(Quiz)
revisions.register(QuizQuestionAssignment)
revisions.register(CourseLessonQuiz)
revisions.register(QuizAttempt)
revisions.register(QuizAnswer)
del revisions
from judge.models.review_coordinator import (
    ContestReviewDependency,
    ReviewStage,
)
