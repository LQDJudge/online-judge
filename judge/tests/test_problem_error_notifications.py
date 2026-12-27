from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from judge.bridge.judge_handler import JudgeHandler, _summarize_internal_error
from judge.models import Language, Notification, Problem, Profile, Submission
from judge.models.notification import NotificationCategory
from judge.utils.problem_data import notify_problem_authors


def _make_language():
    return Language.objects.get_or_create(
        key="PY3",
        defaults={
            "name": "Python 3",
            "short_name": "PY3",
            "common_name": "Python",
            "ace": "python",
            "pygments": "python3",
            "template": "",
            "extension": "py",
        },
    )[0]


@override_settings(LANGUAGE_CODE="en")
class ProblemErrorNotificationTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language = _make_language()
        cls.author_user = User.objects.create_user("owner", "", "pw")
        cls.author, _ = Profile.objects.get_or_create(
            user=cls.author_user, defaults={"language": cls.language}
        )
        cls.curator_user = User.objects.create_user("curator", "", "pw")
        cls.curator, _ = Profile.objects.get_or_create(
            user=cls.curator_user, defaults={"language": cls.language}
        )
        cls.submitter_user = User.objects.create_user("submitter", "", "pw")
        cls.submitter, _ = Profile.objects.get_or_create(
            user=cls.submitter_user, defaults={"language": cls.language}
        )
        cls.admin_user = User.objects.create_superuser(
            "admin", "admin@example.com", "pw"
        )
        cls.admin, _ = Profile.objects.get_or_create(
            user=cls.admin_user, defaults={"language": cls.language}
        )

    def _make_problem(self, code="perr"):
        return Problem.objects.create(
            code=code,
            name="Problem error",
            description="x",
            time_limit=1.0,
            memory_limit=65536,
            points=10,
            partial=False,
        )

    def _make_submission(self, problem):
        return Submission.objects.create(
            user=self.submitter,
            problem=problem,
            language=self.language,
        )

    def test_internal_error_notifies_author_in_app_without_email(self):
        problem = self._make_problem()
        problem.authors.add(self.author)
        problem.curators.add(self.curator)
        submission = self._make_submission(problem)
        error_message = (
            "Traceback\n" "dmoj.error.InternalError: generator timed out (> 20 seconds)"
        )

        with patch("judge.utils.problem_data.log_exception") as log_exception:
            JudgeHandler._notify_problem_authors_on_error(
                SimpleNamespace(name="judge2"), submission.id, error_message
            )

        log_exception.assert_not_called()
        notification = Notification.objects.get(
            owner=self.author,
            category=NotificationCategory.PROBLEM,
        )
        self.assertTrue(
            Notification.objects.filter(
                owner=self.curator,
                category=NotificationCategory.PROBLEM,
            ).exists()
        )
        self.assertIn("generator timed out", notification.html_link)
        self.assertIn(
            reverse("problem_data", args=[problem.code]), notification.html_link
        )
        self.assertEqual(notification.extra_data["problem_code"], problem.code)
        self.assertEqual(notification.extra_data["submission_id"], submission.id)

    def test_checker_error_notification_shows_first_diagnostic_instead_of_marker(self):
        problem = self._make_problem()
        problem.authors.add(self.author)
        submission = self._make_submission(problem)
        diagnostic = "checker.cpp:63:9: error: ‘assert’ was not declared in this scope"
        message = (
            "Traceback\n"
            "dmoj.error.CompileError: checker.cpp: In function ‘int check()’:\r\n"
            "checker.cpp:12:1: warning: unused variable\r\n"
            f"{diagnostic}\r\n"
            "   63 | assert(ok);\r\n"
            "      | ^~~~~~\r\n"
            "checker.cpp:127:1: error: expected declaration\r\n"
            "  127 |\r\n"
            "      |    \r\n"
        )
        with patch("judge.bridge.judge_handler.notify_problem_authors"):
            JudgeHandler._notify_on_internal_error(
                SimpleNamespace(name="judge2"), submission.id, message
            )

        notification = Notification.objects.get(owner=self.author)
        self.assertEqual(notification.extra_data["error_summary"], diagnostic)
        self.assertIn(diagnostic, notification.html_link)

    def test_compiler_summary_handles_carets_and_fatal_errors(self):
        diagnostic = (
            "checker.cpp:12:34: error: a function-definition is not allowed here"
        )
        message = (
            "dmoj.error.CompileError: checker.cpp: In function ‘checkSol()’:\n"
            f"{diagnostic}\n   12 | int main() {{\n      |            ^"
        )
        self.assertEqual(_summarize_internal_error(message), diagnostic)
        fatal = "gen.cpp:1:10: fatal error: " + "x" * 250
        self.assertEqual(
            _summarize_internal_error(
                f"dmoj.error.CompileError: {fatal}\ncompilation terminated."
            ),
            fatal[:240],
        )

    def test_summary_preserves_non_compiler_and_empty_fallbacks(self):
        self.assertEqual(
            _summarize_internal_error(
                "context: error: earlier\nTimeoutError: worker timed out\n"
            ),
            "TimeoutError: worker timed out",
        )
        self.assertEqual(_summarize_internal_error(None), "No error details supplied.")

    def test_internal_error_without_problem_owner_keeps_admin_fallback(self):
        problem = self._make_problem("perrnone")
        submission = self._make_submission(problem)

        with patch("judge.utils.problem_data.log_exception") as log_exception:
            JudgeHandler._notify_problem_authors_on_error(
                SimpleNamespace(name="judge2"),
                submission.id,
                "dmoj.error.InternalError: generator timed out",
            )

        self.assertFalse(Notification.objects.exists())
        log_exception.assert_called()

    def test_internal_error_falls_back_when_in_app_notification_fails(self):
        problem = self._make_problem("perrfail")
        problem.authors.add(self.author)
        submission = self._make_submission(problem)

        with patch(
            "judge.bridge.judge_handler._notify_problem_owners_in_app",
            side_effect=RuntimeError("notification write failed"),
        ), patch(
            "judge.utils.problem_data.log_exception"
        ) as log_exception, self.assertLogs(
            "judge.bridge", level="ERROR"
        ):
            JudgeHandler._notify_problem_authors_on_error(
                SimpleNamespace(name="judge2"),
                submission.id,
                "dmoj.error.InternalError: generator timed out",
            )

        log_exception.assert_called()

    def test_worker_no_response_error_notifies_admins_only(self):
        problem = self._make_problem("perrworker")
        problem.authors.add(self.author)
        problem.curators.add(self.curator)
        submission = self._make_submission(problem)

        with patch(
            "judge.bridge.judge_handler.notify_problem_authors"
        ) as notify_problem_authors, patch(
            "judge.bridge.judge_handler.logger.warning"
        ) as warning:
            JudgeHandler._notify_problem_authors_on_error(
                SimpleNamespace(name="judge2"),
                submission.id,
                "Worker did not send a message in 300 seconds",
            )

        notify_problem_authors.assert_not_called()
        warning.assert_called_once()
        self.assertFalse(
            Notification.objects.filter(
                owner=self.author,
                category=NotificationCategory.PROBLEM,
            ).exists()
        )
        self.assertFalse(
            Notification.objects.filter(
                owner=self.curator,
                category=NotificationCategory.PROBLEM,
            ).exists()
        )
        notification = Notification.objects.get(
            owner=self.admin,
            category=NotificationCategory.PROBLEM,
        )
        self.assertIn("Judge worker timeout", notification.html_link)
        self.assertIn(
            reverse("submission_status", args=[submission.id]),
            notification.html_link,
        )
        self.assertTrue(notification.extra_data["admin_only"])
        self.assertEqual(notification.extra_data["submission_id"], submission.id)

    def test_problem_owner_email_includes_curators(self):
        problem = self._make_problem("perremail")
        curator_user = User.objects.create_user("emailcurator", "c@example.com", "pw")
        curator, _ = Profile.objects.get_or_create(
            user=curator_user, defaults={"language": self.language}
        )
        problem.authors.add(self.author)
        problem.curators.add(curator)

        with patch(
            "judge.utils.problem_data.deferred_send_mail"
        ) as deferred_send_mail, patch(
            "judge.utils.problem_data.log_exception"
        ) as log_exception:
            notify_problem_authors(
                problem,
                "curator email test",
                error_type="Judge Internal Error",
            )

        log_exception.assert_not_called()
        deferred_send_mail.assert_called_once()
        self.assertEqual(
            deferred_send_mail.call_args.kwargs["recipient_list"], ["c@example.com"]
        )
