import json
from datetime import timedelta
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from judge.bridge.django_handler import DjangoHandler
from judge.bridge.judge_list import JudgeList
from judge.models import (
    Comment,
    CommentLock,
    Language,
    ContestParticipation,
    ContestSubmission,
    ProblemData,
    Solution,
    Submission,
    SubmissionSource,
    SubmissionTestCase,
)
from judge.tests import test_contest_spectator_submit as spectator
from judge.tests.bridge_server import bridge_listener
from judge.tests.test_bridge_reliability import FakeJudge


@override_settings(USE_ML=False)
class EditorRunTests(TestCase):
    fixtures = ["language_small"]
    _profile = spectator.ContestSpectatorSubmitTest._profile
    _set_current_participation = (
        spectator.ContestSpectatorSubmitTest._set_current_participation
    )

    def setUp(self):
        spectator.ContestSpectatorSubmitTest.setUp(self)
        cache.clear()
        self.user = self._profile("solver")
        self.client.force_login(self.user.user)
        self.url = reverse("problem_run", args=[self.problem.code])
        self.submit = reverse("problem_submit", args=[self.problem.code])
        self.data = {
            "action": "start",
            "language": "PY3",
            "source": "print(input())",
            "stdin": "4",
        }

    def join(self, role=ContestParticipation.LIVE):
        return self._set_current_participation(
            self.user, role, real_start=timezone.now()
        )

    def test_editorial_workspace_and_lazy_panels_keep_distinct_content_targets(self):
        self.problem.is_public = True
        self.problem.save()
        solution = Solution.objects.create(
            problem=self.problem,
            is_public=True,
            publish_on=timezone.now(),
            content="Unmistakable hint",
        )
        detail = reverse("problem_detail", args=[self.problem.code])
        editorial = solution.get_absolute_url()
        for url, name, obj in [
            (detail, "statement", self.problem),
            (editorial, "editorial", solution),
        ]:
            with self.subTest(tab=name):
                response = self.client.get(url)
                soup = BeautifulSoup(response.content, "html.parser")
                self.assertEqual(
                    soup.select_one("[role=tab][aria-selected=true]")["id"],
                    name + "-tab",
                )
                self.assertEqual(soup.select_one("#editorial-tab")["href"], editorial)
                self.assertIsNotNone(soup.select_one("#panel-source"))
                self.assertEqual("Unmistakable hint" in soup.text, name == "editorial")
                with patch(
                    "judge.views.problem.editor_context", side_effect=AssertionError
                ):
                    fragment = self.client.get(url, {"panel": 1})
                self.assertEqual(fragment["X-Problem-Panel"], name)
                self.assertNotContains(fragment, "problem-workspace")
                self.assertNotContains(fragment, "<script")
                self.assertEqual(
                    fragment.context_data["pagevote"], obj.get_or_create_pagevote()
                )
                self.assertEqual(
                    fragment.context_data["bookmark"], obj.get_or_create_bookmark()
                )
                self.assertEqual(
                    fragment.context_data["comment_content_type_id"],
                    ContentType.objects.get_for_model(obj).pk,
                )
                self.assertEqual(fragment.context_data["comment_object_id"], obj.pk)
        self.assertContains(Client().get(editorial), "Unmistakable hint")
        self.assertContains(self.client.get(self.submit), 'id="editorial-tab"')

    def test_editorial_comment_links_and_locks_are_specific_to_solution(self):
        self.problem.is_public = True
        self.problem.save()
        solution = Solution.objects.create(
            problem=self.problem, is_public=True, publish_on=timezone.now()
        )
        comment = Comment.objects.create(
            content_type=ContentType.objects.get_for_model(solution),
            object_id=solution.pk,
            author=self.user,
            body="A hint",
        )
        detail = reverse("problem_detail", args=[self.problem.code])
        target = {"target_comment": comment.pk}
        self.assertEqual(self.client.get(detail, target).status_code, 404)
        self.assertContains(
            self.client.get(solution.get_absolute_url(), target),
            f'data-target-comment="{comment.pk}"',
        )
        CommentLock.objects.create(
            content_type=ContentType.objects.get_for_model(self.problem),
            object_id=self.problem.pk,
            mode=CommentLock.Mode.DISABLED,
        )
        self.assertNotContains(self.client.get(detail), 'class="comment-area"')
        self.assertContains(
            self.client.get(solution.get_absolute_url(), {"panel": 1}),
            'class="comment-area"',
        )

    def test_author_can_edit_return_to_editorial_and_read_when_locked(self):
        self.problem.authors.add(self.user)
        solution = Solution.objects.create(
            problem=self.problem,
            is_public=True,
            publish_on=timezone.now(),
            content="Original hint",
        )
        editorial = solution.get_absolute_url()
        edit = reverse("problem_edit_solutions", args=[self.problem.code])
        self.assertContains(self.client.get(editorial, {"panel": 1}), "Edit editorial")
        self.assertContains(self.client.get(edit), f'href="{editorial}"')
        data = {
            "content": "Revised hint",
            "is_public": "on",
            "publish_on": "2020-01-01 10:00",
        }
        self.assertRedirects(self.client.post(edit, data), edit)
        self.assertContains(self.client.get(editorial), "Revised hint")
        self.problem.is_locked = True
        self.problem.save(update_fields=["is_locked"])
        locked = self.client.get(editorial)
        self.assertContains(locked, f'href="{edit}"')
        self.assertNotContains(locked, "Edit editorial")
        self.assertContains(
            self.client.get(edit), 'class="problem-editor-readonly" disabled'
        )
        self.assertEqual(
            self.client.post(edit, {**data, "content": "Forbidden"}).status_code, 403
        )
        self.assertContains(self.client.get(editorial), "Revised hint")

    def test_editorial_visibility_applies_to_full_pages_and_fragments(self):
        detail = reverse("problem_detail", args=[self.problem.code])
        editorial = reverse("problem_editorial", args=[self.problem.code])
        solution = Solution.objects.create(
            problem=self.problem, is_public=True, publish_on=timezone.now()
        )

        def check_hidden():
            for params in ({}, {"panel": 1}):
                self.assertEqual(self.client.get(editorial, params).status_code, 404)

        check_hidden()  # Private problem.
        self.problem.is_public = True
        self.problem.save()
        for public, date in [
            (False, timezone.now()),
            (True, timezone.now() + timedelta(days=1)),
        ]:
            solution.is_public, solution.publish_on = public, date
            solution.save()
            self.assertNotContains(self.client.get(detail), 'id="editorial-tab"')
            check_hidden()
        solution.publish_on = timezone.now()
        solution.save()
        self.join()
        self.assertNotContains(self.client.get(detail), 'id="editorial-tab"')
        check_hidden()

    def test_reading_and_direct_editor_links_share_workspace(self):
        self.join()
        detail = reverse("problem_detail", args=[self.problem.code])
        for url, opened in ((detail, 0), (self.submit, 1)):
            response = self.client.get(url)
            self.assertContains(response, f'data-open="{opened}"')
            self.assertContains(response, 'id="panel-details"', count=1)
            self.assertContains(response, 'id="problem_submit"', count=1)
            self.assertNotContains(
                response, reverse("problem_edit", args=[self.problem.code])
            )
            self.assertNotContains(
                response, reverse("ranked_submissions", args=[self.problem.code])
            )

    def test_short_language_lists_expand_by_displayed_name(self):
        self.join()
        detail = reverse("problem_detail", args=[self.problem.code])
        # PY3 is already allowed. Both C++ versions share one displayed name.
        for extra, expanded in (
            ([], True),
            (["CPP17", "CPP20", "C", "JAVA8", "PAS"], True),
            (["PERL"], False),
        ):
            self.problem.allowed_languages.add(*Language.objects.filter(key__in=extra))
            cache.clear()
            page = BeautifulSoup(self.client.get(detail).content, "html.parser")
            self.assertEqual(
                page.select_one("#allowed-langs").has_attr("open"), expanded
            )

    def test_workspace_submission_refreshes_limit_and_contest_history(self):
        self.join()
        with patch.object(Submission, "judge"):
            response = self.editor_post("print(7319)")
        sub = Submission.objects.get()
        self.assertEqual(response.json()["id"], sub.id)
        self.assertEqual(response.json()["left"], 0)
        self.assertFalse(response.json()["allowed"])
        url = reverse(
            "contest_user_submissions",
            args=[
                self.contest.key,
                self.user.username,
                self.problem.code,
            ],
        )
        with patch("judge.views.submission.event.last", return_value=41):
            history = self.client.get(url, {"editor": "1"})
        self.assertContains(history, "data-pending")
        self.assertContains(history, f'data-channel="sub_{sub.id_secret}"')
        self.assertNotContains(history, "print(7319)")
        self.assertContains(
            history, reverse("submission_source_preview", args=[sub.id])
        )
        self.assertIn("no-store", history["Cache-Control"])
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        denied = self.editor_post("print(2)")
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(denied.json()["left"], 0)
        self.assertFalse(denied.json()["allowed"])
        self.assertTrue(denied.json()["errors"])

        Submission.objects.filter(pk=sub.pk).update(status="IE", result="IE")
        finished = self.client.get(
            url, {"editor": 1, "watch": sub.pk, "refresh": 1, "policy": 1}
        )
        policy = json.loads(finished["X-Editor-Policy"])
        self.assertTrue(policy["allowed"])
        self.assertTrue(policy["can_run"])
        self.assertEqual(policy["left"], 1)

    @override_settings(DMOJ_SUBMISSION_LIMIT=1)
    def test_watch_own_submission_across_grading_and_pagination(self):
        self.problem.is_public = True
        self.problem.save()
        url = reverse("user_submissions", args=[self.problem.code, self.user.username])

        def attempt(profile, status):
            return Submission.objects.create(
                user=profile,
                problem=self.problem,
                language=self.language,
                status=status,
            )

        sub = attempt(self.user, "QU")
        other = attempt(self._profile("other_solver"), "G")
        for _ in range(15):
            attempt(self.user, "CE")
        params = {
            "editor": 1,
            "refresh": 1,
            "watch": f"{sub.id},{other.id}",
            "policy": 1,
        }
        response = self.client.get(url, params)
        self.assertNotIn("X-Editor-Policy", response)
        rows = BeautifulSoup(response.content, "html.parser").select("[data-id]")
        self.assertEqual([row["data-id"] for row in rows], [str(sub.id)])
        self.assertEqual(rows[0]["data-pending"], "queued")
        link = rows[0].select_one("summary a")
        self.assertEqual(link["href"], reverse("submission_status", args=[sub.pk]))
        self.assertEqual(link["target"], "_blank")

        Submission.objects.filter(pk=sub.pk).update(status="G")
        self.assertContains(self.client.get(url, params), 'data-pending="grading"')
        Submission.objects.filter(pk=sub.pk).update(status="CE")
        response = self.client.get(url, params)
        self.assertNotContains(response, "data-pending")
        self.assertTrue(json.loads(response["X-Editor-Policy"])["allowed"])

    def editor_post(self, source, **data):
        context = (
            f"{self.user.current_contest_id}:{self.contest_problem.pk}"
            if self.user.current_contest_id
            else "practice"
        )
        return self.client.post(
            self.submit,
            {
                "language": self.language.pk,
                "source": source,
                "submission_context": context,
                **data,
            },
            HTTP_X_REQUESTED_WITH="ProblemEditor",
        )

    @patch.object(Submission, "judge")
    def test_duplicate_in_progress_reuses_attempt_and_changed_code_can_submit(
        self, judge
    ):
        self.join()
        self.contest_problem.max_submissions = 3
        self.contest_problem.save()
        first = self.editor_post('print("A")').json()
        Submission.objects.filter(pk=first["id"]).update(status="G")
        repeated = self.editor_post('print("A")', repeat_of=first["id"]).json()
        self.assertEqual(repeated["id"], first["id"])
        self.assertEqual(repeated["left"], 2)
        self.assertFalse(repeated["confirm"])
        changed = self.editor_post('print("a")').json()
        self.assertNotEqual(changed["id"], first["id"])
        self.assertEqual(changed["left"], 1)
        older = self.editor_post('print("A")').json()
        self.assertEqual(older["id"], first["id"])
        self.assertEqual(older["left"], 1)
        self.assertEqual(judge.call_count, 2)

    @patch.object(Submission, "judge")
    def test_duplicate_finished_needs_confirmation_for_exact_previous_id(self, judge):
        self.problem.is_public = True
        self.problem.save()
        code = "print(123)"
        first = self.editor_post(code).json()
        Submission.objects.filter(pk=first["id"]).update(status="CE")
        repeat = self.editor_post(code)
        self.assertEqual(repeat.status_code, 409)
        self.assertTrue(repeat.json()["confirm"])
        self.assertEqual(repeat.json()["url"], first["url"])
        self.assertNotIn(code, repeat.content.decode())
        self.assertEqual(judge.call_count, 1)

        second = self.editor_post(code, repeat_of=first["id"]).json()
        self.assertNotEqual(first["id"], second["id"])
        Submission.objects.filter(pk=second["id"]).update(status="D", result="AC")
        stale = self.editor_post(code, repeat_of=first["id"])
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["id"], second["id"])
        self.assertEqual(judge.call_count, 2)

    @patch.object(Submission, "judge")
    def test_practice_attempt_does_not_trigger_contest_confirmation(self, judge):
        self.problem.is_public = True
        self.problem.save()
        code = "print(1)"
        practice = self.editor_post(code).json()
        self.join()
        official = self.editor_post(code).json()
        self.assertNotEqual(practice["id"], official["id"])
        self.assertEqual(official["left"], 0)
        self.assertEqual(judge.call_count, 2)

    def test_stale_editor_cannot_switch_between_practice_and_contest(self):
        self.problem.is_public = True
        self.problem.save()

        def rendered_context():
            doc = BeautifulSoup(self.client.get(self.submit).content, "html.parser")
            return doc.select_one("input[name=submission_context]")["value"]

        practice = rendered_context()
        self.join()
        contest = rendered_context()
        self.assertNotEqual(practice, contest)
        for bad in (practice, ""):
            response = self.editor_post("print(1)", submission_context=bad)
            self.assertEqual(response.status_code, 409)
            self.assertFalse(response.json()["allowed"])
        self.user.remove_contest()
        response = self.editor_post("print(2)", submission_context=contest)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Submission.objects.exists())

    @patch.object(Submission, "judge")
    def test_rate_limit_returns_json_and_retry_time(self, judge):
        self.join()
        self.contest.rate_limit = 1
        self.contest.save()
        self.contest_problem.max_submissions = 3
        self.contest_problem.save()
        first = self.editor_post("print(1)").json()
        self.assertTrue(first["next"])
        response = self.editor_post("print(2)")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["next"], first["next"])
        self.assertGreater(int(response["Retry-After"]), 0)
        self.assertEqual(judge.call_count, 1)

    @patch.object(Submission, "judge")
    def test_hidden_subtasks_are_consistent_across_list_editor_and_live_rows(
        self, judge
    ):
        self.problem.is_public = True
        self.problem.save()
        self.contest.format_name = "ioi16"
        self.contest.save()
        self.contest_problem.hidden_subtasks = "1"
        self.contest_problem.save()
        self.join()
        pk = self.editor_post("print(1)").json()["id"]
        own = reverse("user_submissions", args=[self.problem.code, self.user.username])
        contest = reverse(
            "contest_user_submissions",
            args=[self.contest.key, self.user.username, self.problem.code],
        )
        with patch("judge.views.submission.event.last", return_value=42):
            self.assertNotContains(self.client.get(own, {"editor": 1}), "data-channel")
        Submission.objects.filter(pk=pk).update(
            status="D", result="WA", case_points=71, case_total=100, time=0.159
        )
        for batch, points in [(1, 51), (2, 20)]:
            SubmissionTestCase.objects.create(
                submission_id=pk,
                case=batch,
                batch=batch,
                status="WA",
                points=points,
                total=60 if batch == 1 else 40,
            )

        for response in [
            self.client.get(url, params)
            for url in (own, contest)
            for params in ({"editor": 1}, {})
        ] + [self.client.get(reverse("submission_single_query"), {"id": pk})]:
            self.assertContains(response, "20 / 100")
            self.assertNotContains(response, "71 / 100")
            self.assertNotContains(response, "159 ms")
        self.assertNotContains(self.client.get(own, {"editor": 1}), "Wrong Answer")
        self.assertNotContains(
            self.client.get(own, {"editor": 1, "status": "WA"}), f'data-id="{pk}"'
        )
        stats = self.client.get(own, {"results": 1}).json()["results_json"]
        self.assertEqual(
            [r["code"] for r in stats["categories"] if r["count"]], ["HIDDEN"]
        )
        ranked = reverse("ranked_submissions", args=[self.problem.code])
        self.assertNotContains(
            self.client.get(ranked, {"editor": 1}), f'data-id="{pk}"'
        )
        self.contest.authors.add(self.user)
        cache.clear()
        self.assertContains(self.client.get(own, {"editor": 1}), "71 / 100")

    def test_workspace_invalid_source_does_not_submit(self):
        self.join()
        response = self.client.post(
            self.submit,
            {"language": self.language.pk, "source": " "},
            HTTP_X_REQUESTED_WITH="ProblemEditor",
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()["errors"])
        self.assertFalse(Submission.objects.exists())

    def test_public_history_source_requires_access(self):
        self.problem.is_public = True
        self.problem.save()
        sub = Submission.objects.create(
            problem=self.problem,
            language=self.language,
            user=self.user,
            status="D",
            result="WA",
            case_points=60.125,
            case_total=100,
        )
        SubmissionSource.objects.create(submission=sub, source="print(123)")
        SubmissionTestCase.objects.create(submission=sub, case=3, status="WA")
        preview = reverse("submission_source_preview", args=[sub.pk])
        data = self.client.get(preview, {"editor": 1}).json()
        self.assertEqual(data["source"], "print(123)")
        self.assertEqual(set(data), {"source", "highlighted_source"})
        self.assertIn("highlight", data["highlighted_source"])
        own = reverse("user_submissions", args=[self.problem.code, self.user.username])
        self.assertContains(self.client.get(own, {"editor": 1}), "60.13 / 100")
        self.client.force_login(self._profile("viewer").user)
        self.assertEqual(self.client.get(preview, {"editor": 1}).status_code, 403)
        history = reverse("chronological_submissions", args=[self.problem.code])
        self.assertNotContains(self.client.get(history, {"editor": 1}), preview)
        self.client.logout()
        self.assertNotContains(self.client.get(history, {"editor": 1}), preview)
        page = self.client.get(reverse("problem_detail", args=[self.problem.code]))
        self.assertNotContains(page, 'id="problem_submit"')
        self.assertContains(page, self.submit)

    def test_hidden_results_stay_hidden_in_history_and_preview(self):
        participation = self.join()
        self.contest_problem.is_result_hidden = True
        self.contest_problem.show_testcases = True
        self.contest_problem.save()
        sub = Submission.objects.create(
            problem=self.problem,
            language=self.language,
            user=self.user,
            contest_object=self.contest,
            status="D",
            result="WA",
            case_points=71,
            case_total=100,
            time=0.159,
            memory=1024,
        )
        ContestSubmission.objects.create(
            submission=sub,
            participation=participation,
            problem=self.contest_problem,
        )
        SubmissionSource.objects.create(submission=sub, source="print(456)")
        SubmissionTestCase.objects.create(submission=sub, case=7, status="WA")
        response = self.client.get(
            reverse(
                "contest_user_submissions",
                args=[
                    self.contest.key,
                    self.user.username,
                    self.problem.code,
                ],
            ),
            {"editor": 1},
        )
        self.assertContains(response, "Hidden")
        for private in (
            "Wrong Answer",
            "case-WA",
            "71 / 100",
            "159 ms",
            "MiB",
            "print(456)",
        ):
            self.assertNotContains(response, private)
        preview = self.client.get(
            reverse("submission_source_preview", args=[sub.pk]), {"editor": 1}
        )
        self.assertEqual(preview.json()["source"], "print(456)")
        self.assertNotIn("failed", preview.json())
        Submission.objects.filter(pk=sub.pk).update(status="G", result=None)
        with patch("judge.views.submission.event.last", return_value=99):
            history = self.client.get(
                reverse(
                    "contest_user_submissions",
                    args=[
                        self.contest.key,
                        self.user.username,
                        self.problem.code,
                    ],
                ),
                {"editor": 1},
            )
        self.assertContains(history, "data-pending")
        self.assertNotContains(history, sub.id_secret)

    def test_web_bridge_ownership_limits_and_file_warning(self):
        self.join()
        ProblemData.objects.create(
            problem=self.problem, fileio_input="SUM.INP", fileio_output="SUM.OUT"
        )
        page = self.client.get(self.submit)
        self.assertContains(page, "SUM.INP")
        self.assertContains(page, "run-file-note")
        self.assertContains(page, 'id="run-button"')
        self.assertContains(page, 'id="statement-tab"')
        pool = JudgeList()
        judge = FakeJudge(problems=[self.problem.code])
        judge.invocation_protocol = 1
        pool.register(judge)
        address = self.enterContext(bridge_listener(DjangoHandler, pool))
        self.enterContext(override_settings(BRIDGED_DJANGO_CONNECT=address))
        start = self.client.post(
            self.url, {**self.data, "limits": "ignored", "file_io": "ignored"}
        )
        self.assertEqual(start.status_code, 202)
        token = start.json()["id"]
        packet = judge.sent[0]
        self.assertEqual(packet["name"], "custom-invocation-request")
        self.assertEqual(
            packet["request"],
            {
                "language": "PY3",
                "source": "print(input())",
                "stdin": "4",
                "limits": {
                    "cpu_seconds": 1,
                    "wall_seconds": 3,
                    "memory_kib": 65536,
                    "output_bytes": 65536,
                },
            },
        )
        poll = {"action": "status", "id": token}
        self.assertEqual(self.client.post(self.url, poll).json()["status"], "RUNNING")
        self.assertEqual(self.client.post(self.url, self.data).status_code, 429)
        with patch("time.time", return_value=timezone.now().timestamp() + 4):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 409)
        other = Client()
        other.force_login(self._profile("other").user)
        self.assertEqual(
            other.post(self.url, {**poll, "action": "cancel"}).status_code, 404
        )
        self.assertEqual(len(judge.sent), 1)
        pool.invocations.complete(
            judge,
            {
                "request-id": token,
                "result": {
                    "status": "EXIT_ZERO",
                    "stdout": "4",
                    "time": 0.01,
                    "memory": 128,
                    "stdout_b64": "not exposed",
                },
            },
        )
        self.assertEqual(other.post(self.url, poll).status_code, 404)
        self.assertEqual(
            self.client.post(self.url, poll).json(),
            {"status": "EXIT_ZERO", "stdout": "4", "time": 0.01, "memory": 128},
        )
        self.assertFalse(Submission.objects.exists())

    def test_access_and_input_validation_precede_quota_and_dispatch(self):
        self.assertEqual(Client().post(self.url, self.data).status_code, 302)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        self.join()
        self.assertEqual(
            Client(enforce_csrf_checks=True).post(self.url, self.data).status_code, 403
        )
        for bad in (
            {"language": "JAVA"},
            {"source": " "},
            {"stdin": "é" * 131073},
            {"source": "x" * 65537},
        ):
            self.assertEqual(
                self.client.post(self.url, {**self.data, **bad}).status_code, 400
            )
        with patch("judge.invocation.bridge", return_value={"status": "QUEUED"}):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 202)
        self.problem.banned_users.add(self.user)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)

    @patch("judge.invocation.bridge", return_value={"status": "QUEUED"})
    def test_run_uses_grading_languages_and_skips_uploads(self, bridge):
        self.join()
        for key in ("PYPY3", "SCAT", "OUTPUT"):
            language = Language.objects.create(key=key, name=key, common_name=key)
            self.judge.runtimes.add(language)
            data = {**self.data, "language": key}
            self.assertEqual(self.client.post(self.url, data).status_code, 400)
            self.problem.allowed_languages.add(language)

        page = BeautifulSoup(self.client.get(self.submit).content, "html.parser")
        for key in ("SCAT", "OUTPUT"):
            option = page.select_one(f'option[data-runtime="{key}"]')
            self.assertEqual(option["data-upload"], "1")
            response = self.client.post(self.url, {**self.data, "language": key})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["status"], "UNSUPPORTED")
        bridge.assert_not_called()

        option = page.select_one('option[data-runtime="PYPY3"]')
        self.assertEqual(option["data-upload"], "0")
        data = {**self.data, "language": "PYPY3"}
        self.assertEqual(self.client.post(self.url, data).status_code, 202)
        self.assertEqual(bridge.call_args.args[0]["request"]["language"], "PYPY3")

    def test_spectator_cannot_use_editor_as_bypass(self):
        self.join(ContestParticipation.SPECTATE)
        page = self.client.get(self.submit)
        self.assertNotContains(page, 'id="run-button"')
        self.assertNotContains(page, 'id="attempts-left"')
        self.assertContains(page, "You’re spectating")
        self.assertRegex(page.content.decode(), r'id="submit-button"[^>]*disabled')
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)

    def test_cooldown_and_no_judge(self):
        self.contest.rate_limit = 1
        self.contest.save()
        self.join()
        with patch(
            "judge.views.problem.last_nth_submitted_date_in_contest",
            return_value=timezone.now(),
        ):
            response = self.client.post(self.url, self.data)
            self.assertEqual(response.status_code, 429)
            self.assertIn("Retry-After", response)
            self.assertRegex(
                self.client.get(self.submit).content.decode(),
                r'id="submit-button"[^>]*disabled',
            )
        self.judge.runtimes.clear()
        page = self.client.get(self.submit)
        self.assertNotContains(page, 'id="run-button"')
        self.assertNotContains(page, 'id="submit-button"')
        self.assertEqual(self.client.post(self.url, self.data).status_code, 400)

    @override_settings(DMOJ_SUBMISSION_LIMIT=1)
    def test_pending_submission_limit_recovers_without_using_run_quota(self):
        self.join()
        submission = Submission.objects.create(
            user=self.user, problem=self.problem, language=self.language, status="QU"
        )
        self.assertNotContains(self.client.get(self.submit), 'id="run-button"')
        denied = self.editor_post("print(42)")
        self.assertEqual(denied.status_code, 429)
        self.assertTrue(denied.json()["busy"])
        self.assertFalse(denied.json()["allowed"])
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        Submission.objects.filter(pk=submission.pk).update(status="D")
        self.assertContains(self.client.get(self.submit), 'id="run-button"')

    def test_start_quota_does_not_block_status_or_cancel(self):
        self.join()
        with patch(
            "judge.invocation.bridge", return_value={"status": "QUEUED"}
        ) as bridge:
            self.assertEqual(self.client.post(self.url, self.data).status_code, 202)
            response = self.client.post(self.url, self.data)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response["Retry-After"], "3")
            self.assertEqual(response.json()["status"], "RATE_LIMITED")
            bridge.assert_called_once()
            for action in ("status", "cancel"):
                response = self.client.post(
                    self.url, {"action": action, "id": "a" * 32}
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(bridge.call_args.args[0]["action"], action)

    def test_cache_outage_does_not_dispatch(self):
        self.join()
        with patch("judge.invocation.bridge") as bridge, patch(
            "judge.utils.ratelimit._rate_cache", side_effect=OSError
        ), self.assertLogs(level="WARNING"):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 503)
            bridge.assert_not_called()


class EditorSchedulingTests(SimpleTestCase):
    def setUp(self):
        self.pool = JudgeList()
        self.queue = self.pool.invocations
        self.worker = self.add_worker(0)

    def add_worker(self, index):
        worker = FakeJudge(name=str(index), load=index)
        worker.invocation_protocol = 1
        self.pool.register(worker)
        return worker

    def enqueue(self, n):
        return self.queue.enqueue(
            str(n), n, "aplusb", {"language": "PY3", "source": "private"}
        )

    def poll(self, n, cancel=False):
        return self.queue.lookup(str(n), n, "aplusb", cancel)["status"]

    def complete(self, n):
        self.queue.complete(
            self.worker, {"request-id": str(n), "result": {"status": "EXIT_ZERO"}}
        )

    def test_graded_work_first_then_run_with_matching_owner_only(self):
        self.pool.judge(100, "aplusb", "PY3", "x", None, 0)
        self.enqueue(1)
        self.pool.judge(101, "aplusb", "PY3", "x", None, 4)
        self.pool.on_judge_free(self.worker, 100)
        self.assertEqual(self.worker.submitted, [100, 101])
        self.assertEqual(self.poll(1), "QUEUED")
        self.pool.on_judge_free(self.worker, 101)
        self.assertEqual(self.poll(1), "RUNNING")
        self.complete(999)
        self.assertTrue(self.worker.working)
        self.assertEqual(self.poll(1, True), "STOPPING")
        self.assertEqual(self.worker.sent[-1]["name"], "terminate-custom-invocation")
        self.assertTrue(self.worker.working)
        self.complete(1)
        self.assertEqual(self.poll(1), "CANCELLED")
        self.assertFalse(self.worker.working)

    @override_settings(INVOCATION_QUEUE_SIZE=1)
    def test_one_fifth_cap_and_bounded_queue(self):
        for i in range(1, 10):
            self.add_worker(i)
        for i in range(3):
            self.enqueue(i)
        self.assertEqual(len(self.queue.active), 2)
        self.assertEqual(self.enqueue(3)["status"], "BUSY")
        self.assertEqual(self.poll(2, True), "CANCELLED")
        self.enqueue(3)
        self.assertNotIn("private", str(self.pool.status(detail=True)))
        self.complete(0)
        self.assertEqual(self.poll(3), "RUNNING")

    @patch("judge.bridge.invocations.monotonic")
    def test_expiry_unsupported_worker_timeout_and_retention(self, clock):
        clock.return_value = 10
        self.worker.invocation_protocol = 0
        self.assertEqual(self.enqueue(1)["status"], "UNAVAILABLE")
        self.worker.invocation_protocol = 1
        self.enqueue(1)
        self.enqueue(2)
        clock.return_value = 25
        self.queue.sweep()
        self.assertEqual(self.poll(2), "EXPIRED")
        clock.return_value = 51
        self.queue.sweep()
        self.assertTrue(self.worker.disconnected)
        self.assertEqual(self.poll(1), "DISCONNECTED")
        clock.return_value = 150
        self.assertEqual(self.poll(1), "NOT_FOUND")
        self.assertFalse(self.queue.users)

    def test_disconnect_does_not_requeue_and_stale_result_is_ignored(self):
        self.enqueue(1)
        self.enqueue(2)
        replacement = self.add_worker(0)
        self.assertEqual(self.poll(1), "DISCONNECTED")
        self.assertEqual(self.poll(2), "RUNNING")
        self.complete(2)
        self.assertTrue(replacement.working)
