from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from judge.models import (
    Contest,
    ContestParticipation,
    ContestProblem,
    ContestSubmission,
    Course,
    CourseContest,
    Language,
    Organization,
    Problem,
    ProblemGroup,
    Profile,
    Submission,
)
from judge.models.contest_review import ContestPublicRequest, ContestReviewRun
from judge.auto_review.publication import publication_decision_token
from judge.auto_review.review_context import current_content_hash


def _make_language():
    lang, _ = Language.objects.get_or_create(
        key="PY3",
        defaults={
            "name": "Python 3",
            "short_name": "PY3",
            "common_name": "Python",
            "ace": "python",
            "pygments": "python3",
            "template": "",
        },
    )
    return lang


class ContestDecisionViewTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language = _make_language()
        au = User.objects.create_user("vauthor", "va@x.com", "pw")
        cls.author, _ = Profile.objects.get_or_create(
            user=au, defaults={"language": cls.language}
        )
        adu = User.objects.create_superuser("vadmin", "vad@x.com", "pw")
        cls.admin, _ = Profile.objects.get_or_create(
            user=adu, defaults={"language": cls.language}
        )

    def setUp(self):
        now = timezone.now()
        self.contest = Contest.objects.create(
            key="vdc",
            name="View Decision Contest",
            description="x",
            start_time=now,
            end_time=now + timedelta(hours=3),
            is_visible=False,
            is_rated=False,
            format_name="default",
        )
        self.contest.authors.add(self.author)
        ContestReviewRun.objects.create(
            contest=self.contest,
            triggered_by=self.author,
            input_hash=current_content_hash(self.contest),
        )
        self.pr = ContestPublicRequest.objects.create(
            contest=self.contest, requested_by=self.author
        )

    def test_non_admin_forbidden(self):
        self.client.force_login(self.author.user)
        resp = self.client.post("/contest/vdc/review/accept", {"feedback": "x"})
        self.assertEqual(resp.status_code, 403)
        self.pr.refresh_from_db()
        self.assertEqual(self.pr.status, ContestPublicRequest.PENDING)

    def test_admin_accept(self):
        self.client.force_login(self.admin.user)
        resp = self.client.post(
            "/contest/vdc/review/accept",
            {"feedback": "great", "override_reason": "Reviewed by administrator"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        self.pr.refresh_from_db()
        self.assertEqual(self.pr.status, ContestPublicRequest.APPROVED)
        self.assertEqual(self.pr.override_reason, "Reviewed by administrator")
        self.contest.refresh_from_db()
        self.assertTrue(self.contest.is_visible)

    def test_admin_reject(self):
        self.client.force_login(self.admin.user)
        resp = self.client.post(
            "/contest/vdc/review/reject", {"feedback": "Not suitable for publication."}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        self.pr.refresh_from_db()
        self.assertEqual(self.pr.status, ContestPublicRequest.REJECTED)

    def test_queue_publish_and_mark_private_preserve_contest_activity(self):
        organization = Organization.objects.create(
            name="Test Organization", slug="testorg", registrant=self.admin
        )
        self.contest.organizations.add(organization)
        self.contest.private_contestants.add(self.author)
        self.contest.is_rated = True
        self.contest.access_code = "private-join-code"
        self.contest.save(update_fields=["is_rated", "access_code"])

        participation = ContestParticipation.objects.create(
            contest=self.contest, user=self.author, score=100, score_final=100
        )
        group, _ = ProblemGroup.objects.get_or_create(
            name="Contest Publication", defaults={"full_name": "Contest Publication"}
        )
        problem = Problem.objects.create(
            code="decisiontest",
            name="Decision Test",
            group=group,
            time_limit=1,
            memory_limit=65536,
            points=1,
        )
        row = ContestProblem.objects.create(
            contest=self.contest, problem=problem, order=1, points=100
        )
        submission = Submission.objects.create(
            problem=problem,
            user=self.author,
            language=self.language,
            status="D",
            result="AC",
        )
        contest_submission = ContestSubmission.objects.create(
            submission=submission, problem=row, participation=participation, points=100
        )
        run = self.contest.review_runs.get()
        run.current_stale = True
        run.save(update_fields=["current_stale"])
        self.pr.review_run = run
        self.pr.save(update_fields=["review_run"])

        self.client.force_login(self.admin.user)
        queue = self.client.get(
            "/internal/problem_queue?tab=contest_requests", HTTP_ACCEPT_LANGUAGE="en"
        )
        self.assertContains(queue, "The scheduled start time has passed.")
        self.assertContains(queue, "New participants will need a join code.")
        self.assertContains(queue, "This contest needs re-review.")
        self.assertNotContains(queue, self.contest.access_code)
        url = "/contest/vdc/review/accept"
        token = publication_decision_token(self.pr)
        self.assertEqual(
            self.client.post(url, {"request_token": "stale"}).status_code, 400
        )
        self.contest.refresh_from_db()
        self.assertFalse(self.contest.is_visible)
        self.assertTrue(self.contest.organizations.exists())
        self.assertTrue(self.contest.private_contestants.exists())
        self.assertEqual(
            self.client.post(url, {"request_token": token}).status_code, 200
        )
        self.pr.refresh_from_db()
        self.contest.refresh_from_db()
        self.assertEqual(self.pr.status, ContestPublicRequest.APPROVED)
        self.assertTrue(self.contest.is_visible)
        self.assertTrue(self.contest.is_locked)
        self.assertTrue(self.contest.is_rated)
        self.assertFalse(self.contest.is_organization_private)
        self.assertFalse(self.contest.is_private)
        self.assertFalse(self.contest.organizations.exists())
        self.assertFalse(self.contest.private_contestants.exists())
        self.assertEqual(self.contest.access_code, "private-join-code")
        self.assertEqual(
            self.client.post(url, {"request_token": token}).status_code, 400
        )

        public_queue = self.client.get(
            "/internal/problem_queue?tab=public_contests", HTTP_ACCEPT_LANGUAGE="en"
        )
        private_url = "/internal/contest_queue/vdc/mark_private"
        self.assertContains(public_queue, f'action="{private_url}"')
        self.assertContains(public_queue, "This contest is running.")
        self.assertEqual(self.client.get(private_url).status_code, 405)
        self.client.force_login(self.author.user)
        self.assertEqual(self.client.post(private_url).status_code, 403)
        self.client.force_login(self.admin.user)
        self.assertTrue(self.client.post(private_url).json()["success"])
        self.contest.refresh_from_db()
        self.pr.refresh_from_db()
        self.assertFalse(self.contest.is_visible)
        self.assertTrue(self.contest.is_locked)
        self.assertTrue(self.contest.is_rated)
        self.assertEqual(self.contest.access_code, "private-join-code")
        self.assertEqual(self.pr.status, ContestPublicRequest.APPROVED)
        self.assertNotContains(
            self.client.get("/internal/problem_queue?tab=public_contests"),
            f'action="{private_url}"',
        )

        participation.refresh_from_db()
        contest_submission.refresh_from_db()
        submission.refresh_from_db()
        self.assertEqual(participation.score, 100)
        self.assertEqual(contest_submission.points, 100)
        self.assertEqual(submission.result, "AC")

    def test_mark_private_rejects_contest_that_is_now_organization_only(self):
        Contest.objects.filter(pk=self.contest.pk).update(
            is_visible=True, is_organization_private=True
        )
        self.client.force_login(self.admin.user)
        response = self.client.post("/internal/contest_queue/vdc/mark_private")
        self.assertEqual(response.status_code, 409)
        self.contest.refresh_from_db()
        self.assertTrue(self.contest.is_visible)

    def test_queue_publish_preserves_linked_course_contest(self):
        course = Course.objects.create(name="Test Course", slug="test-course")
        self.contest.is_in_course = True
        self.contest.save(update_fields=["is_in_course"])
        link = CourseContest.objects.create(
            course=course, contest=self.contest, points=100
        )
        self.client.force_login(self.admin.user)
        queue = self.client.get(
            "/internal/problem_queue?tab=contest_requests", HTTP_ACCEPT_LANGUAGE="en"
        )
        self.assertContains(queue, "This contest is part of Test Course.")
        self.assertNotContains(queue, 'action="/contest/vdc/review/accept"')
        response = self.client.post(
            "/contest/vdc/review/accept",
            {"request_token": publication_decision_token(self.pr)},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(course.name, response.json()["error"])
        self.pr.refresh_from_db()
        self.contest.refresh_from_db()
        link.refresh_from_db()
        self.assertEqual(self.pr.status, ContestPublicRequest.PENDING)
        self.assertTrue(self.contest.is_in_course)
        self.assertFalse(self.contest.is_visible)
        self.assertEqual(link.points, 100)

    def test_anonymous_forbidden(self):
        # No login at all — the `not is_authenticated` branch of the guard.
        resp = self.client.post("/contest/vdc/review/accept", {"feedback": "x"})
        self.assertEqual(resp.status_code, 403)
        self.pr.refresh_from_db()
        self.assertEqual(self.pr.status, ContestPublicRequest.PENDING)

    def test_superuser_can_publish_without_a_request(self):
        # Superusers can publish directly, including without a pending request.
        self.pr.delete()
        self.client.force_login(self.admin.user)
        resp = self.client.post("/contest/vdc/review/accept", {"feedback": "x"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        self.contest.refresh_from_db()
        self.assertTrue(self.contest.is_visible)
        self.assertTrue(self.contest.is_locked)
