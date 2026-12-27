"""All code samples and model coefficients in these tests are synthetic."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from bs4 import BeautifulSoup
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from judge.ai_detector import LANGUAGES, load_model, predict
from judge.models import (
    Contest,
    ContestAIReport,
    ContestAIResult,
    ContestParticipation,
    ContestProblem,
    ContestSubmission,
    Language,
    LanguageTemplate,
    Problem,
    ProblemData,
    ProblemGroup,
    Profile,
    Quiz,
    Submission,
    SubmissionSource,
)
from judge.tasks import run_contest_ai_detection

PROGRAM = (
    "for i in range(10):\n    if i:\n        if i > 2:\n            print(i)\n"
    + "i += 1\n" * 70
)


def dummy_model():
    head = {"coef": [0] * (5 * 8192), "bias": 2}
    base = dict(
        heads=[head] * 3,
        center=[0] * 3,
        spread=[1] * 3,
        mix=[1, 0, 0, 0],
        offset=0,
        low=0,
        high=1,
        threshold=1,
        calibration={"slope": 1, "intercept": -1},
    )
    screened = dict(base, screen=head, minimum=1)
    return {
        "schema": 2,
        "calibration_prior": 0.5,
        "languages": {
            "Python": base,
            "C++": screened,
            "Java": dict(screened, trees=[["tabs", 0, 1, -1]], weight=1, floor=0.5),
        },
    }


class PredictorTests(SimpleTestCase):
    def test_single_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.json"
            model = dummy_model()
            path.write_text(json.dumps(model))
            self.addCleanup(load_model.cache_clear)
            digest, states = load_model(path)
            self.assertEqual(len(digest), 64)
            self.assertIs(load_model(path)[1], states)
            loop = "int i=0;while(i<3){if(i>0){if(i==1){i++;}}i++;}" + "i++;" * 70
            cpp = predict(states, "int main(){" + loop + "}", "C++")
            java = predict(states, "class Main{void f(){" + loop + "}}", "Java")
            py = predict(states, PROGRAM, "Python")
            for result in (cpp, java, py):
                self.assertEqual(result.decision, "ai_like")
                self.assertTrue(0 < result.benchmark_probability < 1)
            self.assertGreater(java.benchmark_probability, cpp.benchmark_probability)
            self.assertAlmostEqual(py.benchmark_probability, 0.7310585786)
            states["Python"]["threshold"] = 2
            self.assertEqual(
                predict(states, PROGRAM, "Python"),
                ("uncertain", py.benchmark_probability),
            )
            states["Python"]["offset"] = -2
            self.assertEqual(
                predict(states, PROGRAM, "Python").decision, "historical_like"
            )
            del model["languages"]["Java"]
            path.write_text(json.dumps(model))
            load_model.cache_clear()
            with self.assertRaises(RuntimeError):
                load_model(path)

    def test_calibration_is_independent_of_category(self):
        states = dummy_model()["languages"]
        for intercept, expected in [(-1000, 0), (-2, 0.5), (1000, 1)]:
            states["Python"]["calibration"] = dict(slope=1, intercept=intercept)
            decision, p = predict(states, PROGRAM, "Python")
            self.assertEqual(decision, "ai_like")
            self.assertAlmostEqual(p, expected)
            self.assertTrue(0 < p < 1)

    def test_invalid_calibration_is_rejected(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.json"
            model = dummy_model()
            for slope in (0, -1, float("nan"), float("inf")):
                model["languages"]["Java"]["calibration"] = dict(
                    slope=slope, intercept=1
                )
                path.write_text(json.dumps(model))
                with self.assertRaises(RuntimeError):
                    load_model(path)

    def test_evidence_before_scoring(self):
        for lang in LANGUAGES:
            for source in [None, "", "x" * 33000, "a=1"]:
                self.assertEqual(
                    predict({}, source, lang), ("insufficient_evidence", None)
                )
        for source in [
            "# comment " * 500 + "\nprint(1)",
            "x = 1\n" * 200,
            PROGRAM + "if :",
        ]:
            self.assertEqual(
                predict({}, source, "Python"), ("insufficient_evidence", None)
            )
        self.assertEqual(
            predict({}, PROGRAM + "print(i)", "Python", PROGRAM),
            ("insufficient_evidence", None),
        )
        self.assertEqual(
            predict({}, PROGRAM, "Python", "x=42"), ("insufficient_evidence", None)
        )
        self.assertEqual(
            predict({}, PROGRAM, "Pascal"), ("insufficient_evidence", None)
        )


@override_settings(
    AI_DETECTOR_MODEL_PATH="/private/model.json", MOSS_API_KEY=None, LANGUAGE_CODE="en"
)
class ContestDetectionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.lang, _ = Language.objects.update_or_create(
            key="PY3",
            defaults=dict(
                name="Python 3",
                short_name="PY3",
                common_name="Python",
                ace="python",
                pygments="python3",
            ),
        )
        self.manager = self.profile("manager")
        self.participant = self.profile("competitor")
        now = timezone.now()
        self.contest = Contest.objects.create(
            key="aisample",
            name="AI sample",
            start_time=now - timezone.timedelta(hours=2),
            end_time=now - timezone.timedelta(hours=1),
            is_visible=True,
        )
        self.contest.authors.add(self.manager)
        self.problem = Problem.objects.create(
            code="checkai",
            name="AI sample problem",
            description="Sample",
            group=ProblemGroup.objects.create(name="ai", full_name="AI test"),
            time_limit=1,
            memory_limit=65536,
            points=100,
            is_public=True,
        )
        self.cp = ContestProblem.objects.create(
            contest=self.contest, problem=self.problem, points=100, order=1
        )
        self.part = ContestParticipation.objects.create(
            user=self.participant, contest=self.contest
        )
        self.contest_url = reverse("contest_view", args=[self.contest.key])
        self.url = reverse("contest_ai_detection", args=[self.contest.key])
        self.delete = reverse("contest_ai_detection_delete", args=[self.contest.key])
        self.client.force_login(self.manager.user)

    def profile(self, name):
        user = User.objects.create_user(name)
        return Profile.objects.get_or_create(
            user=user, defaults={"language": self.lang}
        )[0]

    def submit(self, points, code, part=None, language=None, status="D"):
        part = part or self.part
        sub = Submission.objects.create(
            user=part.user,
            problem=self.problem,
            language=language or self.lang,
            contest_object=self.contest,
            points=points,
            status=status,
        )
        ContestSubmission.objects.create(
            submission=sub, participation=part, problem=self.cp, points=points
        )
        if code is not None:
            SubmissionSource.objects.create(submission=sub, source=code)
        return sub

    def start(self):
        with patch.object(
            run_contest_ai_detection, "delay", return_value=SimpleNamespace(id="sample")
        ) as enqueue:
            response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        report = ContestAIReport.objects.get(contest=self.contest)
        enqueue.assert_called_once_with(self.contest.pk, str(report.request_id))
        return report

    def expire_cooldown(self):
        ContestAIReport.objects.filter(contest=self.contest).update(
            requested_at=timezone.now() - timezone.timedelta(minutes=30)
        )

    def run_job(self, report):
        with patch(
            "judge.ai_detector.load_model",
            return_value=("b" * 64, dummy_model()["languages"]),
        ), patch.object(run_contest_ai_detection, "update_state"):
            return run_contest_ai_detection.run(self.contest.pk, str(report.request_id))

    def test_curator_can_manage_reports(self):
        curator = self.profile("curator")
        self.contest.curators.add(curator)
        self.client.force_login(curator.user)
        self.assertContains(self.client.get(self.contest_url), self.url)
        self.submit(100, PROGRAM)
        self.run_job(self.start())
        self.assertContains(self.client.get(self.url), "73.1%")
        self.assertRedirects(self.client.post(self.delete), self.url)
        self.assertFalse(ContestAIResult.objects.exists())
        self.assertNotContains(self.client.get(self.url), "73.1%")

    def assert_screen_inaccessible(self):
        self.assertNotContains(self.client.get(self.contest_url), self.url)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        for url in (self.url, self.delete):
            self.assertEqual(self.client.post(url).status_code, 403)

    @override_settings(AI_DETECTOR_MODEL_PATH=None)
    def test_disabled_feature_blocks_author(self):
        self.assert_screen_inaccessible()
        self.assertFalse(ContestAIReport.objects.exists())

    def test_participant_cannot_manage_reports(self):
        report = self.start()
        self.client.force_login(self.participant.user)
        self.assert_screen_inaccessible()
        self.assertEqual(ContestAIReport.objects.get().request_id, report.request_id)

    def test_cooldown_is_shared_and_survives_deletion(self):
        curator = self.profile("curator")
        self.contest.curators.add(curator)
        self.assertContains(self.client.get(self.url), "Run AI detection")
        self.submit(100, PROGRAM)
        report = self.start()
        self.client.force_login(curator.user)
        with patch.object(run_contest_ai_detection, "delay") as enqueue:
            self.assertContains(self.client.get(self.url), "Running AI detection")
            self.assertRedirects(self.client.post(self.url), self.url)
            self.assertEqual(self.run_job(report), 1)
            self.assertEqual(self.run_job(report), 0)
            response = self.client.get(self.url)
            self.assertContains(response, "Next run available")
            self.assertNotContains(response, "Refresh report")
            self.assertNotContains(response, "Running AI detection")
            self.assertRedirects(self.client.post(self.url), self.url)
            self.assertRedirects(self.client.post(self.delete), self.url)
            self.assertRedirects(self.client.post(self.url), self.url)
            enqueue.assert_not_called()
        report.refresh_from_db()
        self.assertIsNone(report.request_id)
        self.assertIsNone(report.completed_at)
        self.assertEqual(report.model_digest, "")
        self.assertFalse(report.results.exists())
        self.expire_cooldown()
        self.start()

    def test_delete_pending_report_cancels_job(self):
        self.submit(100, PROGRAM)
        report = self.start()
        self.assertRedirects(self.client.post(self.delete), self.url)
        self.assertEqual(self.run_job(report), 0)
        self.assertNotContains(self.client.get(self.url), "Running AI detection")
        self.assertFalse(report.results.exists())

    def test_report_filters_sort_and_counts(self):
        self.submit(100, PROGRAM)
        other = ContestParticipation.objects.create(
            contest=self.contest, user=self.profile("another")
        )
        self.submit(100, "print(1)", part=other)
        report = self.start()
        self.assertEqual(self.run_job(report), 2)
        self.expire_cooldown()
        response = self.client.get(self.url)
        self.assertContains(response, "Refresh report")
        self.assertEqual(response.context["participant_count"], 2)
        self.assertEqual(response.context["review_count"], 1)
        self.assertEqual(response.context["rows"][0][0], self.participant.pk)
        by_name = self.client.get(self.url, {"sort": "name"})
        self.assertEqual(by_name.context["rows"][0][0], other.user_id)
        filtered = self.client.get(self.url, {"filter": "review"})
        self.assertEqual(len(filtered.context["rows"]), 1)
        self.assertEqual(filtered.context["rows"][0][0], self.participant.pk)
        self.assertEqual(filtered.context["rows"][0][2], 1)

    def test_ranking_labels_profile_and_lazy_source(self):
        self.contest.problem_label_script = 'function(n) return "Q" .. (n + 1) end'
        self.contest.save()
        ContestProblem.objects.create(
            contest=self.contest,
            quiz=Quiz.objects.create(code="intro", title="Intro"),
            order=0,
            points=1,
        )
        submission = self.submit(100, PROGRAM)
        self.run_job(self.start())
        response = self.client.get(self.url)
        self.assertContains(response, 'title="AI sample problem"')
        self.assertContains(response, ">Q2</a>")
        self.assertNotContains(response, ">Q1</a>")
        self.assertContains(response, reverse("user_page", args=["competitor"]))
        self.assertContains(
            response, reverse("submission_status", args=[submission.pk])
        )
        source = reverse("submission_source_preview", args=[submission.pk])
        self.assertContains(response, 'data-source="' + source + '"')
        self.assertContains(response, "Open full submission")
        self.assertNotContains(response, "for i in range(10)")
        preview = self.client.get(source)
        self.assertIn("no-store", preview["Cache-Control"])
        self.assertIn('class="highlight"', preview.json()["highlighted_source"])
        self.assertIn('class="filename"', preview.json()["highlighted_source"])
        SubmissionSource.objects.filter(submission=submission).update(
            source="<script>alert(1)</script>"
        )
        escaped = self.client.get(source).json()["highlighted_source"]
        self.assertNotIn("<script>", escaped)
        self.assertIn("&lt;", escaped)
        missing = self.submit(0, None)
        self.assertEqual(
            self.client.get(
                reverse("submission_source_preview", args=[missing.pk])
            ).status_code,
            404,
        )
        self.client.force_login(self.profile("observer").user)
        self.assertEqual(self.client.get(source).status_code, 403)

    def test_run_view_rerun_delete(self):
        old = self.submit(90, "print(42)")
        winner = self.submit(90, PROGRAM)
        newer = self.submit(10, PROGRAM)
        self.submit(100, PROGRAM, status="G")
        virtual = ContestParticipation.objects.create(
            user=self.participant, contest=self.contest, virtual=1
        )
        self.submit(100, PROGRAM, part=virtual)
        spectate = ContestParticipation.objects.create(
            user=self.manager,
            contest=self.contest,
            virtual=ContestParticipation.SPECTATE,
        )
        short = self.submit(50, "print(42)", part=spectate)
        report = self.start()
        self.assertEqual(self.run_job(report), 4)
        self.assertEqual(
            dict(report.results.values_list("submission_id", "decision")),
            {
                old.pk: "insufficient_evidence",
                winner.pk: "ai_like",
                newer.pk: "ai_like",
                short.pk: "insufficient_evidence",
            },
        )
        response = self.client.get(self.url)
        soup = BeautifulSoup(response.content, "html.parser")
        links = soup.select("a.ai-score")
        self.assertEqual(len(links), 2)
        self.assertEqual(
            links[0]["href"], reverse("submission_status", args=[newer.pk])
        )
        self.assertEqual(links[0].strong.text, "73.1%")
        self.assertEqual(links[1].strong.text, "—")
        self.assertEqual(response.context["rows"][0][2], 1)
        self.assertEqual(
            [option["value"] for option in soup.find("template").find_all("option")],
            [reverse("submission_status", args=[s.pk]) for s in (newer, winner, old)],
        )
        self.assertContains(response, "Insufficient evidence")
        self.assertContains(response, "AI-like")
        self.assertIsNone(report.results.get(submission=short).benchmark_probability)
        self.assertContains(response, "competitor")
        self.assertNotContains(response, "print(42)")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(response, 'href="' + self.url + '"')
        self.assertNotContains(
            response, reverse("contest_moss", args=[self.contest.key])
        )
        self.expire_cooldown()
        rerun = self.start()
        self.assertEqual(self.run_job(report), 0)
        self.assertEqual(self.run_job(rerun), 4)
        self.assertEqual(self.client.get(self.delete).status_code, 405)
        self.assertEqual(self.client.post(self.delete).status_code, 302)
        self.assertFalse(ContestAIResult.objects.exists())
        self.assertEqual(self.run_job(rerun), 0)
        self.assertEqual(Submission.objects.get(pk=winner.pk).points, 90)

    def test_peak_across_languages_and_flag_on_another_attempt(self):
        cpp = Language.objects.create(
            key="CPP17", name="C++", short_name="CPP17", common_name="C++"
        )
        low = self.submit(100, "first")
        high = self.submit(0, "second", language=cpp)
        flagged = self.submit(50, "third")
        results = {
            "first": ("historical_like", 0.02),
            "second": ("uncertain", 0.91),
            "third": ("ai_like", 0.85),
        }
        with patch(
            "judge.ai_detector.predict",
            side_effect=lambda _, source, *args: results[source],
        ):
            self.run_job(self.start())

        response = self.client.get(self.url, {"filter": "review"})
        soup = BeautifulSoup(response.content, "html.parser")
        self.assertEqual(len(soup.select("a.ai-score")), 1)
        link = soup.select_one("a.ai-score")
        self.assertEqual(link.strong.text, "91.0%")
        self.assertEqual(link["href"], reverse("submission_status", args=[high.pk]))
        self.assertIsNotNone(link.select_one(".fa-flag"))
        self.assertIn("Uncertain", link["title"])
        options = soup.find("template").find_all("option")
        self.assertEqual(
            [opt["data-source"] for opt in options],
            [
                reverse("submission_source_preview", args=[s.pk])
                for s in (high, flagged, low)
            ],
        )
        self.assertIn("85.0% · AI-like", options[1].string)
        self.assertIn("2.0% · Historical-like", options[2].string)

    def test_low_scores_are_visible_without_a_flag(self):
        self.submit(100, PROGRAM)
        with patch(
            "judge.ai_detector.predict", return_value=("historical_like", 0.002)
        ):
            self.run_job(self.start())
        response = self.client.get(self.url)
        link = BeautifulSoup(response.content, "html.parser").select_one("a.ai-score")
        self.assertEqual(link.strong.text, "<1%")
        self.assertIsNone(link.select_one(".fa-flag"))
        self.assertEqual(response.context["review_count"], 0)

    def test_normalized_duplicates_and_incremental_refresh(self):
        first = self.submit(90, PROGRAM)
        self.submit(0, PROGRAM.replace("\n", "  \r\n"))
        oversized = self.submit(0, PROGRAM + " " * 32000)
        with patch("judge.ai_detector.predict", wraps=predict) as score:
            report = self.start()
            self.assertEqual(self.run_job(report), 3)
            self.assertEqual(score.call_count, 1)
            self.assertIsNone(
                report.results.get(submission=oversized).benchmark_probability
            )

            self.expire_cooldown()
            self.submit(100, PROGRAM)
            self.submit(20, PROGRAM + "print(42)")
            self.assertEqual(self.run_job(self.start()), 5)
            self.assertEqual(score.call_count, 2)
            self.expire_cooldown()
            self.run_job(self.start())
            self.assertEqual(score.call_count, 2)

            SubmissionSource.objects.filter(submission=first).update(source="print(1)")
            self.expire_cooldown()
            self.run_job(self.start())
            self.assertEqual(score.call_count, 3)
            self.assertIsNone(
                report.results.get(submission=first).benchmark_probability
            )

            ContestAIReport.objects.filter(pk=report.pk).update(model_digest="a" * 64)
            self.expire_cooldown()
            self.run_job(self.start())
            self.assertEqual(score.call_count, 6)

    def test_starter_changes_invalidate_scores_and_removed_sources_clear_them(self):
        submission = self.submit(100, PROGRAM)
        report = self.start()
        self.run_job(report)
        self.assertEqual(report.results.get().decision, "ai_like")
        template = LanguageTemplate.objects.create(
            problem=self.problem, language=self.lang, source=PROGRAM
        )
        self.expire_cooldown()
        self.run_job(self.start())
        self.assertIsNone(report.results.get().benchmark_probability)
        template.delete()
        self.expire_cooldown()
        self.run_job(self.start())
        self.assertEqual(report.results.get().decision, "ai_like")
        SubmissionSource.objects.filter(submission=submission).delete()
        self.expire_cooldown()
        self.run_job(self.start())
        self.assertIsNone(report.results.get().benchmark_probability)

    def test_template_and_unsupported_tasks(self):
        self.submit(100, PROGRAM + "print(1)")
        report = self.start()
        LanguageTemplate.objects.create(
            problem=self.problem, language=self.lang, source=PROGRAM
        )
        self.run_job(report)
        self.assertEqual(report.results.get().decision, "insufficient_evidence")
        LanguageTemplate.objects.all().delete()
        ProblemData.objects.create(problem=self.problem, use_ioi_signature=True)
        self.expire_cooldown()
        self.run_job(self.start())
        self.assertEqual(report.results.get().decision, "insufficient_evidence")

    def test_failure_preserves_previous_report(self):
        sub = self.submit(100, PROGRAM)
        report = self.start()
        self.run_job(report)
        self.expire_cooldown()
        self.submit(0, PROGRAM + "print(7)")
        rerun = self.start()
        with patch(
            "judge.ai_detector.predict", side_effect=RuntimeError("failed")
        ), self.assertRaises(RuntimeError):
            self.run_job(rerun)
        self.assertEqual(report.results.get().submission_id, sub.pk)
        self.assertEqual(self.run_job(SimpleNamespace(request_id=uuid4())), 0)

    def test_each_language_is_independent_and_sources_are_optional(self):
        self.submit(100, PROGRAM)
        for key, name in [("CPP17", "C++"), ("JAVA", "Java"), ("C", "C")]:
            language = Language.objects.create(
                key=key, name=name, short_name=key, common_name=name
            )
            self.submit(100, None, language=language)
        report = self.start()
        self.assertEqual(self.run_job(report), 3)
        self.assertEqual(
            dict(
                report.results.values_list(
                    "submission__language__common_name", "decision"
                )
            ),
            {
                "Python": "ai_like",
                "C++": "insufficient_evidence",
                "Java": "insufficient_evidence",
            },
        )

    def test_deleted_during_scoring(self):
        self.submit(100, PROGRAM)
        report = self.start()

        def delete_report(*args):
            ContestAIReport.objects.filter(pk=report.pk).delete()
            return ("ai_like", 0.75)

        with patch("judge.ai_detector.predict", side_effect=delete_report):
            self.assertEqual(self.run_job(report), 0)
        self.assertFalse(ContestAIReport.objects.exists())
        self.assertFalse(ContestAIResult.objects.exists())
