from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, Client
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from judge.models import (
    BlogPost,
    Contest,
    ContestParticipation,
    Language,
    Problem,
    ProblemGroup,
    Profile,
    Rating,
)
from judge.models.problem import Solution


class BookmarkAccessibilityTestCase(TestCase):
    """Test cases for bookmark page accessibility filtering"""

    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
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
        cls.problem_group, _ = ProblemGroup.objects.get_or_create(
            name="test",
            defaults={"full_name": "Test Group"},
        )

    def setUp(self):
        cache.clear()

        self.user = User.objects.create_user(
            username="test_user", password="password123"
        )
        self.profile, _ = Profile.objects.get_or_create(
            user=self.user, defaults={"language": self.language}
        )

        self.client = Client()
        self.client.login(username="test_user", password="password123")

        self.bookmark_url = reverse("user_bookmark")

    def _create_problem(self, code, is_public=True):
        return Problem.objects.create(
            code=code,
            name=f"Test Problem {code}",
            group=self.problem_group,
            time_limit=1.0,
            memory_limit=262144,
            points=1.0,
            is_public=is_public,
        )

    def _create_blogpost(self, slug, visible=True, is_organization_private=False):
        return BlogPost.objects.create(
            title=f"Test Post {slug}",
            slug=slug,
            content="Test content",
            summary="Test summary",
            publish_on=timezone.now() - timedelta(hours=1),
            visible=visible,
            is_organization_private=is_organization_private,
        )

    def _create_contest(self, key, is_visible=True, is_private=False):
        now = timezone.now()
        return Contest.objects.create(
            key=key,
            name=f"Test Contest {key}",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            is_visible=is_visible,
            is_private=is_private,
        )

    def _create_solution(self, problem, is_public=True, publish_in_past=True):
        publish_on = (
            timezone.now() - timedelta(hours=1)
            if publish_in_past
            else timezone.now() + timedelta(hours=1)
        )
        return Solution.objects.create(
            problem=problem,
            is_public=is_public,
            publish_on=publish_on,
            content="Test solution content",
        )

    def _bookmark_object(self, obj):
        bookmark = obj.get_or_create_bookmark()
        bookmark.add_bookmark(self.profile)
        return bookmark

    def test_accessible_problems_shown(self):
        """Test that accessible (public) problems are shown in bookmarks"""
        problem = self._create_problem("pub1", is_public=True)
        self._bookmark_object(problem)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "problems"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(problem, response.context["bookmarks"])

    def test_inaccessible_problems_filtered(self):
        """Test that inaccessible (private) problems are filtered out"""
        problem = self._create_problem("priv1", is_public=False)
        self._bookmark_object(problem)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "problems"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(problem, response.context["bookmarks"])

    def test_accessible_contests_shown(self):
        """Test that accessible (visible) contests are shown in bookmarks"""
        contest = self._create_contest("vis1", is_visible=True)
        self._bookmark_object(contest)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "contests"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(contest, response.context["bookmarks"])

    def test_inaccessible_contests_filtered(self):
        """Test that inaccessible (private) contests are filtered out"""
        contest = self._create_contest("priv1", is_visible=True, is_private=True)
        self._bookmark_object(contest)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "contests"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(contest, response.context["bookmarks"])

    def test_accessible_blogposts_shown(self):
        """Test that accessible (visible) blog posts are shown in bookmarks"""
        post = self._create_blogpost("vis1", visible=True)
        self._bookmark_object(post)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "posts"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(post, response.context["bookmarks"])

    def test_inaccessible_blogposts_filtered(self):
        """Test that inaccessible (invisible) blog posts are filtered out"""
        post = self._create_blogpost("invis1", visible=False)
        self._bookmark_object(post)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "posts"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(post, response.context["bookmarks"])

    def test_accessible_solutions_shown(self):
        """Test that accessible (public, published) solutions are shown in bookmarks"""
        problem = self._create_problem("sol1", is_public=True)
        solution = self._create_solution(problem, is_public=True, publish_in_past=True)
        self._bookmark_object(solution)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "editorials"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(solution, response.context["bookmarks"])

    def test_private_solutions_filtered(self):
        """Test that private solutions are filtered out"""
        problem = self._create_problem("sol2", is_public=True)
        solution = self._create_solution(problem, is_public=False, publish_in_past=True)
        self._bookmark_object(solution)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "editorials"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(solution, response.context["bookmarks"])

    def test_future_solutions_filtered(self):
        """Test that solutions with future publish date are filtered out"""
        problem = self._create_problem("sol3", is_public=True)
        solution = self._create_solution(problem, is_public=True, publish_in_past=False)
        self._bookmark_object(solution)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "editorials"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(solution, response.context["bookmarks"])

    def test_mixed_accessibility(self):
        """Test that only accessible items are shown when mix of accessible and inaccessible"""
        # Create accessible and inaccessible problems
        public_problem = self._create_problem("pub2", is_public=True)
        private_problem = self._create_problem("priv2", is_public=False)

        self._bookmark_object(public_problem)
        self._bookmark_object(private_problem)

        response = self.client.get(
            self.bookmark_url,
            {"tab": "problems"},
        )

        self.assertEqual(response.status_code, 200)
        bookmarks = response.context["bookmarks"]
        self.assertIn(public_problem, bookmarks)
        self.assertNotIn(private_problem, bookmarks)

    def test_pagination_with_filtering(self):
        """Test that pagination works correctly with accessibility filtering"""
        # Create many public problems
        public_problems = []
        for i in range(25):
            problem = self._create_problem(f"pagepub{i}", is_public=True)
            self._bookmark_object(problem)
            public_problems.append(problem)

        # Create some private problems
        for i in range(5):
            problem = self._create_problem(f"pagepriv{i}", is_public=False)
            self._bookmark_object(problem)

        # First page should have 20 items
        response = self.client.get(
            self.bookmark_url,
            {"tab": "problems", "page": 1},
        )

        self.assertEqual(response.status_code, 200)
        # All items in response should be accessible (public)
        for item in response.context["bookmarks"]:
            self.assertTrue(item.is_public)

    @patch("judge.views.user.UserBookMarkPage.paginate_by", 1)
    def test_posts_pagination_and_removal_preserve_the_tab(self):
        first = self._create_blogpost("saved-first")
        second = self._create_blogpost("saved-second")
        self._bookmark_object(first)
        second_bookmark = self._bookmark_object(second)
        page_two = f"{self.bookmark_url}?tab=posts&page=2"

        response = self.client.get(page_two)
        self.assertEqual(
            response.context["first_page_href"], f"{self.bookmark_url}?tab=posts"
        )
        self.assertEqual(list(response.context["bookmarks"]), [second])

        response = self.client.post(page_two, {"remove_object": second.pk}, follow=True)
        self.assertEqual(response.context["current_tab"], "posts")
        self.assertEqual(response.context["page_obj"].number, 1)
        self.assertEqual(list(response.context["bookmarks"]), [first])
        self.assertFalse(second_bookmark.is_bookmarked_by(self.profile))

    def test_invalid_page_and_tab_use_a_valid_bookmark_list(self):
        for page in ("0", "-1", "bad"):
            with self.subTest(page=page):
                response = self.client.get(
                    self.bookmark_url, {"tab": "posts", "page": page}
                )
                self.assertRedirects(response, f"{self.bookmark_url}?tab=posts")
        self.assertEqual(
            self.client.get(self.bookmark_url, {"tab": "unknown"}).context[
                "current_tab"
            ],
            "problems",
        )

    def test_recent_rated_contests_only_link_to_visible_contests(self):
        self.profile.rating = 1500
        self.profile.save(update_fields=["rating"])
        public = self._create_contest("recent_rated_public")
        hidden = self._create_contest("recent_rated_private", is_visible=False)
        for contest in (public, hidden):
            participation = ContestParticipation.objects.create(
                contest=contest,
                user=self.profile,
                virtual=ContestParticipation.LIVE,
                real_start=contest.start_time,
            )
            Rating.objects.create(
                user=self.profile,
                contest=contest,
                participation=participation,
                rank=3,
                rating=1500,
                mean=1500,
                performance=1500,
                last_rated=contest.end_time,
            )
        response = Client().get(reverse("user_page", args=[self.user.username]))
        self.assertEqual(
            [entry["label"] for entry in response.context["recent_rated_contests"]],
            [public.name],
        )
        ranking_url = reverse("contest_ranking", args=[public.key])
        self.assertContains(
            response, f'href="{ranking_url}?user={self.user.username}&amp;virtual=0"'
        )

    def test_recent_rated_contest_links_to_the_standings_rank(self):
        self.profile.rating = 1500
        self.profile.save(update_fields=["rating"])
        contest = self._create_contest("recent_rated_disqualified")
        participation = ContestParticipation.objects.create(
            contest=contest,
            user=self.profile,
            real_start=contest.start_time,
            score=200,
        )
        for username, score, virtual in [
            ("runner_up", 100, ContestParticipation.LIVE),
            ("disqualified_tie", -9999, ContestParticipation.LIVE),
            ("virtual_leader", 300, 1),
        ]:
            user = User.objects.create_user(username=username)
            profile, _ = Profile.objects.get_or_create(
                user=user, defaults={"language": self.language}
            )
            ContestParticipation.objects.create(
                contest=contest,
                user=profile,
                score=score,
                virtual=virtual,
                is_disqualified=score == -9999,
                real_start=contest.start_time,
            )
        Rating.objects.create(
            user=self.profile,
            contest=contest,
            participation=participation,
            rank=1,
            rating=1500,
            mean=1500,
            performance=1500,
            last_rated=contest.end_time,
        )
        url = reverse("user_page", args=[self.user.username])
        response = self.client.get(url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(response.context["recent_rated_contests"][0]["ranking"], 1)

        ContestParticipation.objects.filter(pk=participation.pk).update(
            is_disqualified=True, score=-9999
        )
        response = self.client.get(url, HTTP_ACCEPT_LANGUAGE="en")
        recent = response.context["recent_rated_contests"][0]
        standings = self.client.get(recent["rank_link"])
        self.assertEqual(standings.context["my_rank"], 2)
        self.assertEqual(recent["ranking"], standings.context["my_rank"])
        self.assertContains(response, '&amp;virtual=0">2</a>')

        contest.scoreboard_visibility = Contest.SCOREBOARD_AFTER_CONTEST
        contest.save(update_fields=["scoreboard_visibility"])
        response = Client().get(url)
        self.assertIsNone(response.context["recent_rated_contests"][0]["ranking"])
        self.assertNotContains(response, '&amp;virtual=0">2</a>')
