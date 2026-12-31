import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import unescape
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils.translation import override

from judge.models import (
    BlogPost,
    Contest,
    ContestParticipation,
    ContestProblem,
    ContestSubmission,
    Course,
    Language,
    Notification,
    NotificationProfile,
    Organization,
    Problem,
    ProblemGroup,
    Profile,
    Quiz,
    QuizAnswer,
    QuizAttempt,
    QuizQuestion,
    Rating,
    RecapEdition,
    RecapSnapshot,
    Submission,
    UsernameModerationCase,
)
from judge.models.recap import recap_available
from judge.services.recap.access import Sources
from judge.services.recap.build import capture
from judge.services.recap.cards import PREFERRED, capture_card, card_rows
from judge.services.recap.characters import CHARACTERS, RULES, choose, family_count
from judge.services.recap.context import ICT
from judge.services.recap.editions import (
    generate,
    hide,
    poster_metrics,
    publish,
    validate,
    validate_person,
)
from judge.services.recap.presentation import PASSIVES, PORTRAITS
from judge.services.recap.slides import TITLES, coding_slides, rating_highlight

START = datetime(2026, 1, 1, tzinfo=ICT)
END = START + timedelta(days=10)


class RecapTests(TestCase):
    fixtures = ["language_small"]

    def profile(self, name):
        user = User.objects.create(
            username=name, date_joined=START - timedelta(days=60)
        )
        return Profile.objects.get_or_create(
            user=user, defaults={"language": self.lang}
        )[0]

    def setUp(self):
        clock = patch("judge.services.recap.build.timezone.now", return_value=END)
        clock.start()
        self.addCleanup(clock.stop)
        self.lang = Language.objects.first()
        self.player = self.profile("solver")
        self.problem = Problem.objects.create(
            code="maze",
            name="Maze",
            description="test",
            time_limit=1,
            memory_limit=65536,
            is_public=True,
            points=1800,
            date=START,
            group=ProblemGroup.objects.create(name="g", full_name="Group"),
        )

    def submit(self, at, result="AC", player=None):
        points = int(result == "AC")
        sub = Submission.objects.create(
            user=player or self.player,
            problem=self.problem,
            status="D",
            result=result,
            language=self.lang,
            case_points=points,
            case_total=1,
            points=100 * points,
        )
        Submission.objects.filter(pk=sub.pk).update(date=at)
        return sub

    def facts(self):
        return {s.profile_id: s.facts for s in capture(2026, END)[1]}

    def test_milestone_preserves_fractional_seconds_and_excludes_cutoff(self):
        at = datetime(2026, 12, 9, 23, 21, 49, 227679, tzinfo=ICT)
        cutoff = at + timedelta(microseconds=1)
        self.submit(START)
        milestone = self.submit(at)
        Submission.objects.filter(pk=milestone.pk).update(id=10_000_000)
        with patch("judge.services.recap.build.timezone.now", return_value=cutoff):
            self.assertNotIn("milestone", capture(2026, at)[0])
            edition = RecapEdition.objects.get(pk=generate(2026, cutoff)["edition"])
            self.assertEqual(
                edition.community["milestone"],
                {"number": 10_000_000, "at": at.isoformat()},
            )
            edition.community["milestone"]["at"] = cutoff.isoformat()
            with self.assertRaisesRegex(ValueError, "Invalid milestone"):
                validate(edition)

    def test_cutoff_and_verdict_sequence(self):
        self.submit(START, "WA")
        self.submit(START, "TLE")
        self.submit(START + timedelta(days=4))
        self.submit(END)
        facts = self.facts()[self.player.pk]
        self.assertEqual(facts["coding"]["daily"], [(1, 2), (5, 1)])
        p = facts["problems"]
        self.assertEqual(
            p["persistence"]["verdicts"], [(1, "WA"), (2, "TLE"), (3, "AC")]
        )
        self.assertEqual(p["return"]["missed_on"], "2026-01-01")
        self.assertEqual(p["first_try_full"], 0)
        self.assertEqual(
            facts["share"],
            {"submissions": 3, "solves": 1, "active_days": 2},
        )

        publish(RecapEdition.objects.get(pk=generate(2026, END)["edition"]))
        self.client.force_login(self.player.user)
        page = self.client.get("/recap/")
        self.assertContains(page, 'data-topic="persistence"')
        self.assertNotContains(page, 'data-topic="return"')

    def test_first_solve_breaks_points_tie_and_return_shows_elapsed_days(self):
        self.submit(START, "WA")
        self.submit(START + timedelta(days=4))
        self.problem.pk = None
        self.problem.code = "earlier"
        self.problem.name = "Earlier"
        self.problem.save()
        earlier = self.problem.pk
        self.submit(START + timedelta(days=1))
        self.problem.pk = None
        self.problem.code = "lower"
        self.problem.points = 1200
        self.problem.save()
        self.submit(START)
        hard = self.facts()[self.player.pk]["problems"]["hardest"]
        self.assertEqual((hard["tied"], hard["problem_id"]), (2, earlier))

        publish(RecapEdition.objects.get(pk=generate(2026, END)["edition"]))
        self.client.force_login(self.player.user)
        page = self.client.get("/recap/", HTTP_ACCEPT_LANGUAGE="vi")
        self.assertContains(page, 'href="/problem/earlier"')
        self.assertContains(page, 'href="/problem/maze"')
        self.assertContains(page, "Earlier")
        self.assertContains(page, "4 ngày sau")
        self.assertContains(page, "1/1/2026")
        self.assertContains(page, "5/1/2026")

    def test_tied_periods_and_guess_only_for_unique_month(self):
        topics = {}

        def add(topic, title, *rows, choices=(), **extra):
            topics[topic] = (rows, choices, extra)

        coding = {
            "daily": [[1, 1], [2, 1], [3, 1], [32, 3]],
            "languages": {"Python": 3, "Java": 3},
            "periods": [[3, 3], [0, 0], [3, 3], [0, 0]],
        }
        coding_slides(add, 2026, coding, START.replace(month=2, day=1).date())
        self.assertEqual(topics["days"][2]["series"], coding["daily"])
        self.assertEqual(topics["days"][2]["through"], 32)
        self.assertEqual(len(topics["period"][0]), 2)
        self.assertEqual(topics["period"][2]["series"], [5, 17])
        self.assertEqual(len(topics["languages"][0]), 2)
        self.assertFalse(topics["months"][1])
        self.assertIn("streak", topics)
        coding["daily"][-1][1] = 4
        coding_slides(add, 2026, coding, START.replace(month=2, day=1).date())
        self.assertEqual(len(topics["months"][1]), 2)

        coding.update(
            daily=[[1, 1], [32, 2], [60, 3], [92, 4]], languages={"C++": 8, "Python": 2}
        )
        coding_slides(add, 2026, coding, START.replace(month=4, day=2).date())
        rows, choices, chart = topics["months"]
        self.assertEqual(len(choices), 3)
        self.assertIn(rows[0][0], choices)
        self.assertEqual(len(chart["series"]), 12)
        self.assertIn("80%", topics["languages"][2]["note"])
        coding["languages"]["Python"] = 1
        coding_slides(add, 2026, coding, START.replace(month=4, day=2).date())
        self.assertIsNone(topics["languages"][2]["note"])

    @override("en")
    def test_rating_story_distinguishes_records_and_recoveries(self):
        def highlight(prior, path):
            return (
                rating_highlight(
                    {"debut": True, "results": [{"value": v} for v in path]}, path
                )
                if prior is None
                else rating_highlight(
                    {
                        "debut": False,
                        "prior_peak": prior,
                        "baseline": {"value": path[0]},
                        "results": [{"value": v} for v in path[1:]],
                    },
                    path,
                )
            )

        self.assertIn("Specialist", highlight(None, [1399, 1400]))
        self.assertIn("Grandmaster", highlight(2380, [2350, 2450]))
        self.assertIn("Target", highlight(2990, [2950, 3000]))
        self.assertIn("personal best", highlight(2410, [2390, 2450]))
        self.assertIn("120", highlight(2500, [2400, 2280, 2350, 2400]))
        self.assertIsNone(highlight(2500, [2390, 2450]))
        self.assertIsNone(highlight(None, [1800]))

    def test_first_problem_needs_current_visibility(self):
        self.submit(START)
        edition = RecapEdition.objects.get(pk=generate(2026, END)["edition"])
        publish(edition)
        self.client.force_login(self.player.user)
        self.assertContains(self.client.get("/recap/"), 'href="/problem/maze"')
        Problem.objects.filter(pk=self.problem.pk).update(is_public=False)
        page = self.client.get("/recap/")
        self.assertNotContains(page, 'href="/problem/maze"')
        self.assertContains(page, 'data-topic="first"')

    def test_streak_range_includes_both_endpoints_across_months(self):
        coding = {
            "daily": [[31, 1], [32, 1], [33, 1]],
            "languages": {},
            "periods": [[0, 0]] * 4,
        }
        slides = {}

        def add(topic, title, *rows, **extra):
            slides[topic] = extra

        with override("vi"):
            coding_slides(add, 2026, coding, START.replace(month=2, day=2).date())
        self.assertEqual(slides["streak"]["dates"], ("31/1/2026", "2/2/2026"))

    def test_history_ceiling_uses_unfiltered_primary_key(self):
        self.submit(START)
        with CaptureQueriesContext(connections["default"]) as queries:
            self.facts()
        ceilings = [
            query["sql"].upper()
            for query in queries
            if "SELECT MAX(" in query["sql"].upper()
            and Submission._meta.db_table in query["sql"]
        ]
        self.assertTrue(ceilings)
        for sql in ceilings:
            self.assertNotIn(" JOIN ", sql)
            self.assertNotIn(" WHERE ", sql)

    def test_prior_excluded_submissions_do_not_count_as_attempts(self):
        before = START - timedelta(days=1)
        old = self.submit(before)
        Submission.objects.filter(pk=old.pk).update(
            review_evidence={"output_portfolio": True}
        )
        self.submit(before, "AB")
        self.submit(before, "IE")
        self.submit(START)
        problems = self.facts()[self.player.pk]["problems"]
        self.assertEqual(problems["first_try_full"], 1)
        self.assertEqual(problems["new_full"], 1)
        self.submit(before, "WA")
        self.assertEqual(self.facts()[self.player.pk]["problems"]["first_try_full"], 0)

    def test_author_added_after_publication_does_not_backdate_activity(self):
        late = self.profile("late")
        late.user.date_joined = START + timedelta(days=2)
        late.user.save(update_fields=["date_joined"])
        self.problem.authors.add(late)
        self.submit(START)
        self.assertEqual(generate(2026, END)["profiles"], 1)
        self.submit(START + timedelta(days=3), player=late, result="WA")
        self.assertNotIn(late.pk, self.facts())  # The author's test is not practice.
        Problem.objects.filter(pk=self.problem.pk).update(
            date=START + timedelta(days=3)
        )
        self.assertIn("contributions", self.facts()[late.pk])

    def test_public_memories_disappear_when_problem_becomes_group_only(self):
        self.publish_sample()
        self.client.force_login(self.player.user)
        group = Organization.objects.create(
            name="Math", short_name="Math", slug="math", registrant=self.player
        )
        self.player.organizations.add(group)
        self.problem.organizations.add(group)
        Problem.objects.filter(pk=self.problem.pk).update(is_organization_private=True)
        page = self.client.get("/recap/")
        self.assertContains(page, 'data-topic="problems"')
        self.assertNotContains(page, 'data-topic="persistence"')
        self.assertNotContains(page, 'href="/problem/maze"')

    def test_validate_rejects_unrelated_problem_memory(self):
        edition = self.publish_sample()
        row = edition.recapsnapshot_set.get()
        row.facts["problems"]["persistence"]["problem_id"] = self.problem.pk + 1
        row.save()
        with self.assertRaisesRegex(ValueError, "Missing problem memory source"):
            validate(edition)

    def test_repeat_solve_and_inactive_accounts(self):
        self.profile("idle")
        self.submit(START - timedelta(seconds=1))
        self.submit(START)
        data = self.facts()
        self.assertEqual(list(data), [self.player.pk])
        p = data[self.player.pk]["problems"]
        self.assertEqual(
            (p["window_full"], p["new_full"], p["first_try_full"]), (1, 0, 0)
        )

    def test_creator_impact_threshold_and_self_exclusion(self):
        self.problem.authors.add(self.player)
        self.submit(START)
        for i in range(4):
            self.submit(START, player=self.profile(f"peer{i}"))
        facts = self.facts()[self.player.pk]
        self.assertNotIn("coding", facts)
        self.assertNotIn("impact", facts["contributions"]["problems"])
        self.submit(START, player=self.profile("fifth"))
        self.assertEqual(
            self.facts()[self.player.pk]["contributions"]["problems"]["impact"],
            {"participants": 5, "submissions": 5},
        )

    def test_architect_card_requires_authorship_and_five_public_peers(self):
        self.problem.authors.add(self.player)
        second = Problem.objects.get(pk=self.problem.pk)
        second.pk = None
        second.code = "another"
        second.save()
        second.authors.add(self.player)
        for i in range(4):
            self.submit(START, player=self.profile(f"peer{i}"))
        self.assertNotIn("practice_peers", self.facts()[self.player.pk]["share"])
        self.submit(START, player=self.profile("last"))
        publish(RecapEdition.objects.get(pk=generate(2026, END)["edition"]))
        self.client.force_login(self.player.user)
        stats = self.card_payload(self.client.get("/recap/"))["stats"]
        self.assertEqual([v for _, v in stats], ["2", "5"])
        self.problem.authors.remove(self.player)
        self.assertEqual(self.card_payload(self.client.get("/recap/"))["stats"], [])

    def test_card_shares_attendance_but_protects_private_results(self):
        facts = {
            "share": {},
            "contests": {
                "live": 3,
                "rated_live": 1,
                "requires": {"contest": [1, 2, 3]},
            },
        }
        capture_card("deadline_hunter", facts, Counter(late_contests=3))
        self.assertEqual(facts["share"], {"contests": 3})
        facts["rating"] = {
            "results": [
                {"contest_id": 1, "value": 1750},
                {"contest_id": 2, "value": 1600},
            ]
        }
        capture_card("phoenix_reborn", facts, Counter(recovery=90))
        sources = Sources(self.player, {}, {})
        sources.public_events.update({1: ("Contest", "c1"), 2: ("Final", "c2")})
        self.assertEqual(
            [v for _, v in card_rows("phoenix_reborn", facts["share"], facts, sources)],
            ["90", "1750"],
        )
        del sources.public_events[1]
        self.assertEqual(
            [v for _, v in card_rows("phoenix_reborn", facts["share"], facts, sources)],
            ["3"],
        )

    def test_goodbye_live_totals_order_and_visibility(self):
        end = START + timedelta(hours=1)
        event = Contest.objects.create(
            key="goodbye2026",
            name="Goodbye 2026",
            start_time=START,
            end_time=end,
            is_visible=True,
            is_rated=True,
        )
        task = ContestProblem.objects.create(
            contest=event, problem=self.problem, points=100, order=1
        )
        ContestParticipation.objects.create(
            user=self.profile("entrant"), contest=event, real_start=START
        )
        for virtual, results in [(0, ["AC", "WA"]), (1, ["AC"])]:
            part = ContestParticipation.objects.create(
                user=self.player,
                contest=event,
                virtual=virtual,
                real_start=end if virtual else START,
            )
            for n, result in enumerate(results):
                ContestSubmission.objects.create(
                    submission=self.submit(
                        part.real_start + timedelta(seconds=n + 1), result
                    ),
                    participation=part,
                    problem=task,
                )
        self.assertNotIn("goodbye", capture(2026, end)[0])
        edition = RecapEdition.objects.get(pk=generate(2026, END)["edition"])
        self.assertEqual(
            edition.community["goodbye"],
            {
                "contest_id": event.pk,
                "participants": 2,
                "submissions": 2,
                "accepted": 1,
            },
        )
        edition.community["milestone"] = {"number": 10000000, "at": end.isoformat()}
        edition.save(update_fields=["community"])
        publish(edition)
        for lang, title in [
            ("vi", "Khép lại 2026 cùng nhau"),
            ("en", "One last contest together in 2026"),
        ]:
            with override(lang):
                response = self.client.get("/recap/", HTTP_ACCEPT_LANGUAGE=lang)
                self.assertContains(response, title)
                html = response.content.decode()
                self.assertLess(
                    html.index('data-topic="goodbye"'),
                    html.index('data-topic="milestone"'),
                )
                self.assertIn("/contest/goodbye2026", html)
        Contest.objects.filter(pk=event.pk).update(is_private=True)
        self.assertNotContains(self.client.get("/recap/"), 'data-topic="goodbye"')
        edition.community["goodbye"]["accepted"] = 3
        with self.assertRaisesRegex(ValueError, "Invalid Goodbye totals"):
            validate(edition)

    def test_dq_counts_rating_and_attendance_without_highlight(self):
        end = START + timedelta(hours=1)
        event = Contest.objects.create(
            key="contest",
            name="Contest",
            start_time=START,
            end_time=end,
            is_visible=True,
            is_rated=True,
        )
        event.banned_users.add(self.player)
        part = ContestParticipation.objects.create(
            user=self.player,
            contest=event,
            real_start=START,
            score=-9999,
            is_disqualified=True,
        )
        task = ContestProblem.objects.create(
            contest=event, problem=self.problem, points=100, order=1
        )
        ContestSubmission.objects.create(
            submission=self.submit(end - timedelta(seconds=3)),
            participation=part,
            problem=task,
            points=100,
        )
        Rating.objects.create(
            user=self.player,
            contest=event,
            participation=part,
            rank=1,
            rating=1250,
            mean=1250,
            performance=1200,
            last_rated=end,
        )
        community, rows = capture(2026, END)
        self.assertEqual(community["rated"]["recipients"], 1)
        facts = rows[0].facts
        self.assertTrue(facts["rating"]["debut"])
        self.assertEqual(facts["contests"]["rated_live"], 1)
        self.assertNotIn("finish", facts["contests"])
        publish(RecapEdition.objects.get(pk=generate(2026, END)["edition"]))
        self.client.force_login(self.player.user)
        page = self.client.get("/recap/")
        self.assertContains(page, 'data-topic="rating"')
        self.assertContains(page, 'data-topic="contests"')
        self.assertNotContains(page, 'data-topic="finish"')
        ContestProblem.objects.filter(pk=task.pk).update(is_result_hidden=True)
        self.assertEqual(self.facts(), {})
        self.assertNotContains(self.client.get("/recap/"), 'data-topic="rating"')

    def test_grandmaster_tribute_uses_year_peak_not_crossing_or_latest(self):
        def result(key, day, value):
            start = START + timedelta(days=day)
            event = Contest.objects.create(
                key=key,
                name=key,
                start_time=start,
                end_time=start + timedelta(hours=1),
                is_visible=True,
                is_rated=True,
            )
            part = ContestParticipation.objects.create(
                user=self.player,
                contest=event,
                real_start=start,
                score=100,
            )
            Rating.objects.create(
                user=self.player,
                contest=event,
                participation=part,
                rank=1,
                rating=value,
                mean=value,
                performance=value,
                last_rated=event.end_time,
            )

        result("first", 1, 2415)
        result("peak", 3, 2578)
        result("latest", 5, 2380)
        self.submit(START)
        out = StringIO()
        call_command(
            "recap",
            "generate",
            "--year",
            "2026",
            "--cutoff",
            "2026-01-11",
            stdout=out,
        )
        report = json.loads(out.getvalue())
        self.assertEqual(report["first_grandmasters"], 1)
        self.assertEqual(report["named_grandmasters"], 1)
        community = RecapEdition.objects.get().community
        self.assertEqual(community["gm_tributes"], [[self.player.pk, 2578]])
        Profile.objects.filter(pk=self.player.pk).update(is_unlisted=True)
        self.assertNotIn("gm_tributes", capture(2026, END)[0])
        Profile.objects.filter(pk=self.player.pk).update(is_unlisted=False)
        result("previous", -2, 2400)
        self.assertNotIn("first_gm_by_month", capture(2026, END)[0])

    def test_named_tribute_requires_current_visible_profile(self):
        community = {
            "gm_tributes": [[self.player.pk, 2530]],
            "first_gm_by_month": [[6, 1]],
        }
        self.assertEqual(Sources(None, {}, community).grandmasters, [("solver", 2530)])
        case = UsernameModerationCase.objects.create(
            user=self.player.user, username="solver", public_identity_hidden=True
        )
        self.assertEqual(Sources(None, {}, community).grandmasters, [])
        case.delete()
        Profile.objects.filter(pk=self.player.pk).update(is_unlisted=True)
        self.assertEqual(Sources(None, {}, community).grandmasters, [])

    def test_hidden_grandmaster_does_not_hide_other_public_tributes(self):
        other = self.profile("other")
        edition = self.publish_sample()
        edition.community.update(
            first_gm_by_month=[[6, 2]],
            gm_tributes=[[self.player.pk, 2520], [other.pk, 2411]],
        )
        edition.save(update_fields=["community"])
        Profile.objects.filter(pk=other.pk).update(is_unlisted=True)
        page = self.client.get("/recap/")
        self.assertContains(page, "<strong>solver</strong>")
        self.assertContains(page, "<b>2520</b>")
        self.assertNotContains(page, "<b>2411</b>")
        Profile.objects.filter(pk=self.player.pk).update(is_unlisted=True)
        self.assertNotContains(self.client.get("/recap/"), 'class="honors"')

    def test_course_launch_links_use_current_public_course_slug(self):
        post = BlogPost.objects.create(
            pk=5441, title="Silver", slug="launch", visible=True, publish_on=START
        )
        course = Course.objects.create(
            pk=143, name="Silver", slug="cp-bac", is_public=True
        )
        self.publish_sample()
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        page = self.client.get("/recap/")
        self.assertContains(page, 'href="/course/cp-bac"')
        self.assertNotContains(page, post.get_absolute_url())
        Course.objects.filter(pk=course.pk).update(slug="new-silver")
        self.assertContains(self.client.get("/recap/"), 'href="/course/new-silver"')
        group = Organization.objects.create(
            name="Math", short_name="Math", slug="math", registrant=self.player
        )
        course.organizations.add(group)
        page = self.client.get("/recap/")
        self.assertNotContains(page, "/course/new-silver")
        self.assertContains(page, "Silver")
        BlogPost.objects.filter(pk=post.pk).update(visible=False)
        self.assertNotContains(self.client.get("/recap/"), 'data-topic="announcements"')

    def test_quiz_only_requires_answers_and_never_saves_text(self):
        quiz = Quiz.objects.create(code="quiz", title="Quiz", is_public=True)
        question = QuizQuestion.objects.create(
            title="Q", content="?", question_type="SA"
        )
        for i, answer in enumerate(["[]", "private text", "private text"]):
            at = START + timedelta(days=i)
            attempt = QuizAttempt.objects.create(
                user=self.player,
                quiz=quiz,
                attempt_number=i + 1,
                is_submitted=True,
                end_time=at,
            )
            QuizAttempt.objects.filter(pk=attempt.pk).update(start_time=at)
            QuizAnswer.objects.create(attempt=attempt, question=question, answer=answer)
        facts = self.facts()[self.player.pk]
        self.assertEqual(facts["learning"]["quizzes"]["attempts"], 2)
        self.assertEqual(facts["learning"]["retry"]["active_dates"], 2)
        self.assertNotIn("private text", json.dumps(facts))
        self.assertEqual(facts["share"], {"quizzes": 1})

        publish(RecapEdition.objects.get(pk=generate(2026, END)["edition"]))
        self.client.force_login(self.player.user)
        page = self.client.get("/recap/")
        self.assertNotContains(page, 'data-topic="retry"')
        self.assertContains(page, 'data-topic="quizzes"')
        self.assertContains(page, 'href="/quiz/quiz"')
        Quiz.objects.filter(pk=quiz.pk).update(is_public=False)
        page = self.client.get("/recap/")
        self.assertNotContains(page, 'data-topic="quizzes"')
        self.assertNotContains(page, 'href="/quiz/quiz"')

    def test_learning_card_keeps_only_distinct_count_after_access_loss(self):
        question = QuizQuestion.objects.create(
            title="Q", content="?", question_type="SA"
        )
        for i in range(3):
            quiz = Quiz.objects.create(code=f"quiz{i}", title="Quiz", is_public=True)
            attempt = QuizAttempt.objects.create(
                user=self.player,
                quiz=quiz,
                attempt_number=1,
                is_submitted=True,
                end_time=START + timedelta(days=1),
            )
            QuizAttempt.objects.filter(pk=attempt.pk).update(start_time=START)
            QuizAnswer.objects.create(
                attempt=attempt, question=question, answer="answer"
            )
        publish(RecapEdition.objects.get(pk=generate(2026, END)["edition"]))
        self.client.force_login(self.player.user)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        page = self.client.get("/recap/")
        self.assertContains(page, "You put your knowledge to the test with 3 quizzes.")
        card = self.card_payload(page)
        self.assertEqual(card["stats"], [["quizzes completed", "3"]])
        Quiz.objects.filter(pk=quiz.pk).update(is_public=False)
        page = self.client.get("/recap/")
        self.assertNotContains(page, "You put your knowledge to the test with")
        self.assertNotContains(page, 'data-topic="quizzes"')
        self.assertEqual(self.card_payload(page), card)

    def test_creator_role_revoked(self):
        self.problem.authors.add(self.player)
        publish(RecapEdition.objects.get(pk=generate(2026, END)["edition"]))
        self.client.force_login(self.player.user)
        self.assertContains(self.client.get("/recap/"), 'data-topic="authored"')
        self.problem.authors.remove(self.player)
        self.assertNotContains(self.client.get("/recap/"), 'data-topic="authored"')

    def test_publication_failure_and_rollback(self):
        self.submit(START)

        def build():
            return RecapEdition.objects.get(pk=generate(2026, END)["edition"])

        first = build()
        self.assertIsNone(first.is_live)
        publish(first)
        with patch(
            "judge.services.recap.editions.capture",
            side_effect=ValueError("scan failed"),
        ):
            with self.assertRaisesRegex(ValueError, "scan failed"):
                generate(2026, END)
        failed = RecapEdition.objects.get(is_ready=False)
        with self.assertRaises(ValueError):
            publish(failed, first.pk)
        second = build()
        with self.assertRaises(ValueError):
            publish(second)
        self.assertEqual(RecapEdition.objects.get(is_live=True), first)
        publish(second, first.pk)
        with self.assertRaises(ValueError):
            hide(first)
        publish(first, second.pk)
        hide(first)
        self.assertFalse(RecapEdition.objects.filter(is_live=True).exists())

    def test_invalid_poster_and_duplicate_rows(self):
        self.submit(START)
        edition = RecapEdition.objects.get(pk=generate(2026, END)["edition"])
        row = edition.recapsnapshot_set.get()
        with self.assertRaises(IntegrityError), transaction.atomic():
            RecapSnapshot.objects.create(
                edition=edition,
                profile=self.player,
                character_key=row.character_key,
                facts=row.facts,
            )
        row.facts["share"] = {"private_title": "secret"}
        row.save()
        with self.assertRaisesRegex(ValueError, "poster"):
            publish(edition)
        row.facts["share"] = {}
        del row.facts["coding"]
        row.save()
        with self.assertRaises(ValueError):
            validate(edition)

    def test_command_uses_ict_and_reports_only_aggregates(self):
        self.submit(START)
        out = StringIO()
        call_command(
            "recap", "generate", "--year", "2026", "--cutoff", "2026-01-11", stdout=out
        )
        self.assertNotIn("solver", out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["profiles"], 1)
        self.assertEqual(RecapEdition.objects.get().cutoff_at, END)

    def test_character_priority_and_distinct_problems(self):
        self.assertEqual(len(CHARACTERS), 23)
        for key, metric, minimum in RULES:
            self.assertEqual(choose({metric: minimum}, False)[0], key)
        self.assertEqual(
            choose({"elite_solves": 3, "new_full": 200}, True)[0], "dragon_slayer"
        )
        self.assertEqual(choose({}, True)[0], "new_adventurer")
        self.assertEqual(choose({}, False)[0], "hidden_gem")
        self.assertEqual(family_count([{"dp", "graph"}, {"dp"}]), 2)
        self.assertEqual(family_count([{"dp", "graph"}]), 1)

    def test_group_access_loss_keeps_only_owner_totals(self):
        group = Organization.objects.create(
            name="Math", short_name="Math", slug="math", registrant=self.player
        )
        self.player.organizations.add(group)
        self.problem.organizations.add(group)
        Problem.objects.filter(pk=self.problem.pk).update(is_organization_private=True)
        self.submit(START)
        before = self.facts()[self.player.pk]
        self.assertEqual(
            before["share"], {"submissions": 1, "active_days": 1, "solves": 1}
        )
        self.assertEqual(before["problems"]["requires"]["problem"], [self.problem.pk])
        self.player.organizations.remove(group)
        after = self.facts()[self.player.pk]
        self.assertEqual(after["coding"], before["coding"])
        self.assertNotIn("problems", after)
        self.assertEqual(after["share"], {"submissions": 1, "active_days": 1})

    def test_single_live_across_years_and_ready_constraint(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            RecapEdition.objects.create(year=2026, cutoff_at=END, is_live=True)
        RecapEdition.objects.create(
            year=2026, cutoff_at=END, is_ready=True, is_live=True
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            RecapEdition.objects.create(
                year=2027, cutoff_at=END.replace(year=2027), is_ready=True, is_live=True
            )

    def test_reject_future_unsupported_and_empty_build(self):
        for year, at in [
            (2027, END),
            (2026, START),
            (2026, END + timedelta(seconds=1)),
        ]:
            with self.assertRaises(ValueError):
                generate(year, at)
        self.assertFalse(RecapEdition.objects.exists())
        with self.assertRaisesRegex(ValueError, "Empty personal cohort"):
            generate(2026, END)
        self.assertFalse(RecapEdition.objects.get().is_ready)

    def publish_sample(self):
        self.submit(START, "WA")
        self.submit(START, "WA")
        self.submit(START)
        edition = RecapEdition.objects.get(pk=generate(2026, END)["edition"])
        publish(edition)
        return edition

    def card_payload(self, response):
        raw = response.content.decode().split('data-card="', 1)[1].split('"', 1)[0]
        return json.loads(unescape(raw))

    def test_notify_live_recap_once_across_replacements(self):
        edition = self.publish_sample()
        self.profile("idle")
        notices = Notification.objects.filter(category="recap")
        call_command("recap", "notify", str(edition.pk), stdout=StringIO())
        self.assertFalse(notices.exists())
        call_command("recap", "notify", str(edition.pk), "--send", stdout=StringIO())
        notice = notices.get()
        self.assertEqual(notice.owner_id, self.player.pk)
        self.assertEqual(
            NotificationProfile.objects.get(user=self.player).unread_count, 1
        )
        self.client.force_login(self.player.user)
        self.assertContains(
            self.client.get("/notifications/"), 'href="/recap/"', count=2
        )
        replacement = RecapEdition.objects.get(pk=generate(2026, END)["edition"])
        publish(replacement, edition.pk)
        call_command(
            "recap", "notify", str(replacement.pk), "--send", stdout=StringIO()
        )
        self.assertEqual(notices.count(), 1)
        self.assertEqual(
            NotificationProfile.objects.get(user=self.player).unread_count, 1
        )
        hide(replacement)
        self.assertNotContains(self.client.get("/notifications/"), 'href="/recap/"')

    @patch("judge.views.recap.default_storage")
    def test_recap_media_uses_r2_for_canvas_and_audio(self, storage):
        self.publish_sample()
        self.client.force_login(self.player.user)
        storage.bucket_name = "test-bucket"
        storage.location = "media"
        sign = storage.connection.meta.client.generate_presigned_url
        sign.side_effect = lambda method, Params, ExpiresIn: (
            "https://media.example/" + Params["Key"] + "?a=1&b=2"
        )
        page = self.client.get("/recap/")
        self.assertContains(
            page, "media/recap/2026/audio/moonlit-smooth.mp3?a=1&amp;b=2"
        )
        self.assertContains(page, "media/recap/2026/characters/")
        self.assertContains(page, 'crossorigin="anonymous"')
        self.assertNotContains(page, "/static/recap/mix-1.webp")
        keys = [call.kwargs["Params"]["Key"] for call in sign.call_args_list]
        self.assertEqual(keys.count("media/recap/2026/backgrounds/mix-1.webp"), 1)
        self.assertEqual(len(keys), len(set(keys)))

    def test_navigation_and_public_poster(self):
        self.assertFalse(recap_available())
        edition = self.publish_sample()
        self.assertTrue(recap_available())
        self.client.force_login(self.player.user)
        page = self.client.get("/recap/")
        card = self.card_payload(page)
        self.assertEqual([v for label, v in card["stats"]], ["1", "1"])
        self.assertEqual(
            set(card), {"ability", "passive", "title", "second", "stats", "username"}
        )
        self.assertEqual(card["username"], "solver")
        self.assertContains(page, 'width="1051" height="1496"', count=2)
        self.assertContains(page, 'id="flip"', count=1)
        # Center the opening slide even before the deferred player runs.
        self.assertContains(
            page, '<body class="recap" data-topic="welcome" data-scene="mix-1">'
        )
        self.assertContains(page, 'id="card-preview"', count=1)
        self.assertContains(page, 'class="enlarge"', count=2)
        self.assertContains(page, 'id="copy-card"', count=1)
        self.assertContains(page, 'id="identity" hidden', count=1)
        self.assertContains(page, 'role="img" aria-hidden="true"', count=1)
        Problem.objects.filter(pk=self.problem.pk).update(is_organization_private=True)
        page = self.client.get("/recap/")
        self.assertEqual(self.card_payload(page)["stats"], card["stats"])
        self.assertContains(page, 'id="download"')
        hide(edition)
        self.assertFalse(recap_available())

    def test_card_follows_current_public_identity_and_rank(self):
        edition = self.publish_sample()
        self.assertNotIn("username", edition.recapsnapshot_set.get().facts)
        self.client.force_login(self.player.user)
        self.player.rating = 2415
        self.player.save(update_fields=["rating"])
        User.objects.filter(pk=self.player.user_id).update(username="renamed")
        response = self.client.get("/recap/")
        self.assertEqual(self.card_payload(response)["username"], "renamed")
        self.assertContains(response, 'id="card-frame" class="rating rate-grandmaster')
        case = UsernameModerationCase.objects.create(
            user=self.player.user, username="renamed", public_identity_hidden=True
        )
        self.assertNotIn("username", self.card_payload(self.client.get("/recap/")))
        case.delete()
        Profile.objects.filter(pk=self.player.pk).update(is_unlisted=True)
        self.assertNotIn("username", self.card_payload(self.client.get("/recap/")))

    def test_card_uses_both_locales_for_single_stat(self):
        edition = self.publish_sample()
        snap = edition.recapsnapshot_set.get()
        snap.facts["share"] = {"submissions": 3}
        snap.save()
        self.client.force_login(self.player.user)
        for lang, title, second in (
            ("vi", "Tài năng ẩn giấu", "Hidden Gem"),
            ("en", "Hidden Gem", "Tài năng ẩn giấu"),
        ):
            self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = lang
            card = self.card_payload(self.client.get("/recap/"))
            self.assertEqual((card["title"], card["second"]), (title, second))
            self.assertEqual([v for _, v in card["stats"]], ["3"])

    def test_mixed_group_card_counts_own_activity_without_titles(self):
        self.submit(START)
        group = Organization.objects.create(
            name="Math", short_name="Math", slug="math", registrant=self.player
        )
        self.player.organizations.add(group)
        self.problem = Problem.objects.get(pk=self.problem.pk)
        self.problem.pk = None
        self.problem.code = "groupmaze"
        self.problem.name = "Group secret"
        self.problem.is_organization_private = True
        self.problem.save()
        self.problem.organizations.add(group)
        self.submit(START)
        publish(RecapEdition.objects.get(pk=generate(2026, END)["edition"]))
        self.client.force_login(self.player.user)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        card = self.card_payload(self.client.get("/recap/"))
        self.assertEqual(
            card["stats"], [["active days", "1"], ["problems solved", "2"]]
        )
        self.assertNotIn("Group secret", json.dumps(card))

    def test_learning_card_prefers_distinct_quizzes_and_courses(self):
        facts = {
            "learning": {
                "quizzes": {"distinct": 18, "attempts": 24},
                "courses": {"count": 3},
            }
        }
        capture_card("knowledge_seeker", facts, Counter())
        self.assertEqual(
            poster_metrics(facts, "knowledge_seeker"), {"quizzes": 18, "courses": 3}
        )
        facts["share"]["quizzes"] = 24
        with self.assertRaises(ValueError):
            poster_metrics(facts, "knowledge_seeker")

    def test_card_protects_hidden_tags_but_keeps_personal_counts(self):
        self.submit(START)
        facts = self.facts()[self.player.pk]
        capture_card("algorithm_wizard", facts, Counter(hard_families=5))
        self.assertEqual(facts["share"]["hard_families"], 5)
        sources = Sources(self.player, facts, {})
        facts["problems"]["requires"]["contest"] = [9]
        sources.public_events[9] = ("Contest", "key")
        sources.authorized["contest"].add(9)
        sources.tags_hidden.add(9)
        with self.assertNumQueries(0):
            stats = card_rows("algorithm_wizard", facts["share"], facts, sources)
        self.assertEqual([v for _, v in stats], ["1", "1"])
        sources.public_events.clear()
        self.assertEqual(
            card_rows("algorithm_wizard", facts["share"], facts, sources), stats
        )

    def test_dragon_card_uses_only_qualifying_public_problem_sources(self):
        group = Organization.objects.create(
            name="Math", short_name="Math", slug="math", registrant=self.player
        )
        self.player.organizations.add(group)
        for i, points in enumerate((2800, 2900, 3000, 3000)):
            self.problem = Problem.objects.get(pk=self.problem.pk)
            self.problem.pk = None
            self.problem.code = f"boss{i}"
            self.problem.points = points
            self.problem.is_organization_private = i == 3
            self.problem.save()
            if i == 3:
                self.problem.organizations.add(group)
            self.submit(START + timedelta(minutes=i))
        edition = RecapEdition.objects.get(pk=generate(2026, END)["edition"])
        row = edition.recapsnapshot_set.get()
        self.assertEqual(row.character_key, "dragon_slayer")
        self.assertNotIn(self.problem.pk, row.facts["problems"]["elite_problem_ids"])
        publish(edition)
        self.client.force_login(self.player.user)

        def stats():
            return [
                v for _, v in self.card_payload(self.client.get("/recap/"))["stats"]
            ]

        self.assertEqual(stats(), ["3", "3000"])
        Problem.objects.filter(code="boss2").update(is_public=False)
        self.assertEqual(stats(), ["4"])
        row.facts["problems"]["elite_problem_ids"] = []
        with self.assertRaisesRegex(ValueError, "Invalid elite"):
            validate_person(edition, row.character_key, row.facts)

    def test_group_post_only_card_respects_authorship_and_membership(self):
        group = Organization.objects.create(
            name="Math", short_name="Math", slug="math", registrant=self.player
        )
        self.player.organizations.add(group)
        post = BlogPost.objects.create(
            title="Secret topic",
            slug="secret",
            visible=True,
            publish_on=START,
            is_organization_private=True,
        )
        post.organizations.add(group)
        post.authors.add(self.player)
        publish(RecapEdition.objects.get(pk=generate(2026, END)["edition"]))
        self.client.force_login(self.player.user)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        card = self.card_payload(self.client.get("/recap/"))
        self.assertEqual(card["stats"], [["posts", "1"]])
        self.assertNotIn(post.title, json.dumps(card))
        self.player.organizations.remove(group)
        self.assertEqual(self.card_payload(self.client.get("/recap/"))["stats"], [])
        self.player.organizations.add(group)
        post.authors.remove(self.player)
        self.assertEqual(self.card_payload(self.client.get("/recap/"))["stats"], [])

    def test_group_host_uses_personal_count_without_audience_or_event_name(self):
        group = Organization.objects.create(
            name="Math", short_name="Math", slug="math", registrant=self.player
        )
        self.player.organizations.add(group)
        event = Contest.objects.create(
            key="groupcontest",
            name="Private class title",
            start_time=START,
            end_time=START + timedelta(hours=1),
            is_visible=True,
            is_organization_private=True,
        )
        event.organizations.add(group)
        event.authors.add(self.player)
        edition = RecapEdition.objects.get(pk=generate(2026, END)["edition"])
        publish(edition)
        self.client.force_login(self.player.user)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        card = self.card_payload(self.client.get("/recap/"))
        self.assertEqual(card["stats"], [["contests hosted", "1"]])
        self.assertNotIn(event.name, json.dumps(card))
        self.player.organizations.remove(group)
        self.assertEqual(self.card_payload(self.client.get("/recap/"))["stats"], [])

    def test_virtual_only_fallback_is_separate_from_live_attendance(self):
        facts = {"contests": {"live": 0, "rated_live": 0, "virtual": 2}}
        for key in ("new_adventurer", "hidden_gem"):
            capture_card(key, facts, Counter())
            self.assertEqual(facts["share"], {"virtual": 2})
            with override("vi"):
                self.assertEqual(
                    card_rows(key, poster_metrics(facts, key), facts, None),
                    [("Kỳ thi ảo", "2")],
                )

    def test_all_characters_have_a_safe_empty_card(self):
        for table in (TITLES, PORTRAITS, PASSIVES, PREFERRED):
            self.assertEqual(set(table), CHARACTERS)
        self.assertEqual(len(set(PORTRAITS.values())), 23)
        for key in CHARACTERS:
            facts = {"share": {}}
            capture_card(key, facts, Counter())
            self.assertEqual(
                card_rows(key, poster_metrics(facts, key), facts, None), []
            )
        with self.assertRaises(ValueError):
            poster_metrics({"share": {"hard_families": 5}}, "hidden_gem")
        with self.assertRaises(ValueError):
            poster_metrics(
                {"share": {"participants": 4}, "contributions": {}}, "contest_director"
            )

    def test_hidden_and_community_only(self):
        self.assertEqual(self.client.get("/recap/").status_code, 404)
        edition = self.publish_sample()
        for user in (None, self.profile("idle").user):
            if user:
                user.is_superuser = True
                user.save()
                self.client.force_login(user)
            self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
            response = self.client.get("/recap/", {"profile": self.player.pk})
            self.assertNotContains(response, "The final reveal")
            self.assertContains(response, "Until Next Year")
            self.assertContains(response, "plenty of ACs!")
            self.assertContains(response, "LQDOJ Wrapped 2026")
            self.assertContains(response, 'data-topic="community"')
            self.assertNotContains(response, 'data-topic="character"')
            self.assertNotContains(response, 'id="flip"')
            self.assertNotContains(response, 'id="card-preview"')
            self.assertNotContains(response, 'id="copy-card"')
            self.assertNotContains(response, 'data-topic="persistence"')
            self.assertNotContains(response, "Maze")
            self.assertIn("no-store", response["Cache-Control"])
            self.assertIn("private", response["Cache-Control"])
        hide(edition)
        self.assertEqual(self.client.get("/recap/").status_code, 404)

    def test_vietnamese_and_escaped_problem_title(self):
        self.publish_sample()
        self.client.force_login(self.player.user)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "vi"
        Problem.objects.filter(pk=self.problem.pk).update(
            name="<script>unsafe()</script>"
        )
        response = self.client.get("/recap/")
        self.assertContains(response, "Không bỏ cuộc")
        self.assertContains(response, "Tài năng ẩn giấu")
        self.assertNotContains(response, "<script>unsafe()</script>")

    def test_owner_only_and_current_visibility(self):
        self.publish_sample()
        self.client.force_login(self.player.user)
        response = self.client.get("/recap/?user=someoneelse")
        self.assertContains(response, 'data-topic="character"')
        self.assertContains(response, 'data-topic="persistence"')
        self.assertContains(response, "Maze")
        for field in (
            "requires",
            "hard_families",
            "first_try_full",
            "character_key",
            "hidden_gem",
        ):
            self.assertNotContains(response, field)
        Problem.objects.filter(pk=self.problem.pk).update(is_public=False)
        response = self.client.get("/recap/")
        self.assertNotContains(response, "Maze")
        self.assertNotContains(response, 'data-topic="problems"')
        self.assertContains(response, 'data-topic="submissions"')


class PublicationRaceTest(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_only_one_first_publisher_wins(self):
        candidates = [
            RecapEdition.objects.create(year=2026, cutoff_at=END, is_ready=True)
            for _ in range(2)
        ]
        ready = Barrier(2, timeout=15)

        def race(candidate):
            try:
                ready.wait()
                publish(candidate)
                return candidate.pk
            except ValueError:
                return None
            finally:
                connections.close_all()

        # Exercise the actual database transaction after both builds validate.
        with patch("judge.services.recap.editions.validate", return_value={}):
            with ThreadPoolExecutor(max_workers=2) as pool:
                winners = list(filter(None, pool.map(race, candidates)))
        self.assertEqual(winners, [RecapEdition.objects.get(is_live=True).pk])
