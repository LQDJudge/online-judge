from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from judge.models import Friend, Language, Organization, Profile
from judge.models.profile import (
    get_contribution_rank,
    get_points_rank,
    get_rating_rank,
    get_top_contribution_profile,
    get_top_rating_profile,
    get_top_score_profile,
)
from judge.utils.profile_ranks import build_profile_rank_map
from judge.views.user import UserList


class BuildProfileRankMapTest(TestCase):
    fixtures = ["language_small"]

    def setUp(self):
        self.language = Language.objects.first()

    def make_profile(self, username, **kwargs):
        user = User.objects.create_user(username=username, password="pw")
        defaults = {"language": self.language}
        defaults.update(kwargs)
        return Profile.objects.create(user=user, **defaults)

    def test_leaderboard_ranks_and_scores_ignore_stale_profile_cache(self):
        fields = (
            "contribution_points",
            "points",
            "performance_points",
            "rating",
            "problem_count",
        )
        first = self.make_profile("rank_stale_first", **dict.fromkeys(fields, 100))
        second = self.make_profile("rank_stale_second", **dict.fromkeys(fields, 50))
        Profile.get_cached_instances(first.pk, second.pk)
        # Simulate a bulk update that has not invalidated the shared cache.
        Profile.objects.filter(pk=first.pk).update(**dict.fromkeys(fields, 110))
        self.assertEqual(Profile(id=first.pk).contribution_points, 100)

        for field in fields:
            with self.subTest(field=field):
                response = self.client.get(reverse("user_list"), {"order": "-" + field})
                self.assertEqual(response.status_code, 200)
                rows = response.context["users"]
                self.assertEqual(
                    [
                        (rank, profile.pk, getattr(profile, field))
                        for rank, profile in rows
                    ],
                    [(1, first.pk, 110), (2, second.pk, 50)],
                )

    def test_rank_uses_selected_sort_field_and_ties(self):
        first = self.make_profile("rank_perf_first", performance_points=100, points=0)
        tied_a = self.make_profile(
            "rank_perf_tied_a", performance_points=50, points=1000
        )
        tied_b = self.make_profile(
            "rank_perf_tied_b", performance_points=50, points=500
        )
        fourth = self.make_profile(
            "rank_perf_fourth", performance_points=10, points=2000
        )

        queryset = Profile.objects.filter(is_unlisted=False).order_by(
            "-performance_points", "id"
        )
        profiles = [first, tied_a, tied_b, fourth]

        with self.assertNumQueries(3):
            rank_map = build_profile_rank_map(
                queryset, profiles, "-performance_points", {"performance_points"}
            )

        self.assertEqual(
            rank_map,
            {
                first.id: 1,
                tied_a.id: 2,
                tied_b.id: 2,
                fourth.id: 4,
            },
        )

    def test_find_user_uses_friends_scope_and_sorted_row_position(self):
        viewer = self.make_profile("find_viewer", rating=None)
        first = self.make_profile("find_first", rating=1500)
        target = self.make_profile("find_target", rating=1500)
        self.make_profile("find_unfollowed", rating=2000)
        unlisted = self.make_profile("find_unlisted", rating=2000, is_unlisted=True)
        inactive = self.make_profile("find_inactive", rating=2100)
        inactive.user.is_active = False
        inactive.user.save(update_fields=["is_active"])
        for profile in (first, target, unlisted, inactive):
            Friend.make_follow(viewer, profile)
        self.client.force_login(viewer.user)

        search = self.client.get(
            reverse("leaderboard_user_search"), {"friend": "true", "term": "find_"}
        )
        self.assertEqual(
            {row["text"] for row in search.json()["results"]},
            {"find_viewer", "find_first", "find_target"},
        )

        with patch.object(UserList, "paginate_by", 2):
            for order, page, rank in (("rating", "2", 2), ("-rating", "1", 1)):
                with self.subTest(order=order):
                    response = self.client.get(
                        reverse("user_ranking_redirect"),
                        {"order": order, "friend": "true", "handle": target.username},
                        follow=True,
                    )
                    self.assertEqual(response.status_code, 200)
                    query = parse_qs(urlsplit(response.redirect_chain[0][0]).query)
                    self.assertEqual(query["friend"], ["true"])
                    self.assertEqual(query["order"], [order])
                    self.assertEqual(query["page"], [page])
                    self.assertIn(
                        (rank, target.pk),
                        [(r, profile.pk) for r, profile in response.context["users"]],
                    )
                    sort_link = response.context["sort_links"]["rating"]
                    sort_query = parse_qs(urlsplit(sort_link).query)
                    self.assertEqual(sort_query["friend"], ["true"])
                    self.assertNotIn("page", sort_query)

        for handle in ("find_unfollowed", "find_inactive", "find_unlisted"):
            response = self.client.get(
                reverse("user_ranking_redirect"), {"friend": "true", "handle": handle}
            )
            self.assertEqual(response.status_code, 404)

    def test_friends_redirects_anonymous_visitors_back_after_login(self):
        response = self.client.get(reverse("user_list"), {"friend": "true"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            parse_qs(urlsplit(response["Location"]).query)["next"],
            [reverse("user_list") + "?friend=true"],
        )

    def test_ascending_rank_matches_null_first_ordering(self):
        unrated = self.make_profile("rank_unrated", rating=None)
        lower = self.make_profile("rank_lower_rating", rating=100)
        higher = self.make_profile("rank_higher_rating", rating=200)

        queryset = Profile.objects.filter(is_unlisted=False).order_by("rating", "id")
        profiles = [unrated, lower, higher]

        with self.assertNumQueries(3):
            rank_map = build_profile_rank_map(queryset, profiles, "rating", {"rating"})

        self.assertEqual(
            rank_map,
            {
                unrated.id: 1,
                lower.id: 2,
                higher.id: 3,
            },
        )

    def test_descending_rank_places_null_after_non_null_values(self):
        higher = self.make_profile("rank_desc_higher", rating=200)
        lower = self.make_profile("rank_desc_lower", rating=100)
        unrated = self.make_profile("rank_desc_unrated", rating=None)

        queryset = Profile.objects.filter(is_unlisted=False).order_by("-rating", "id")
        with self.assertNumQueries(3):
            rank_map = build_profile_rank_map(
                queryset, [higher, lower, unrated], "-rating", {"rating"}
            )

        self.assertEqual(
            rank_map,
            {
                higher.id: 1,
                lower.id: 2,
                unrated.id: 3,
            },
        )

    def test_combined_counts_use_one_query_for_large_pages(self):
        first = self.make_profile("rank_combined_first", performance_points=100)
        second = self.make_profile("rank_combined_second", performance_points=50)
        queryset = Profile.objects.filter(is_unlisted=False).order_by(
            "-performance_points", "id"
        )

        with self.assertNumQueries(1):
            rank_map = build_profile_rank_map(
                queryset,
                [first, second],
                "-performance_points",
                {"performance_points"},
                combine_counts=True,
            )

        self.assertEqual(rank_map, {first.id: 1, second.id: 2})


class StandingsEligibilityCacheTest(TransactionTestCase):
    fixtures = ["language_small"]

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def profile(self, username, score, *, active=True, unlisted=False):
        return Profile.objects.create(
            user=User.objects.create_user(username=username, is_active=active),
            language=Language.objects.first(),
            rating=score,
            performance_points=score,
            contribution_points=score,
            is_unlisted=unlisted,
        )

    def test_disabling_and_restoring_updates_warm_ranks_and_widgets(self):
        leader = self.profile("eligible_leader", 200)
        second = self.profile("eligible_second", 100)
        unlisted = self.profile("eligible_unlisted", 300, active=False, unlisted=True)
        inactive = self.profile("eligible_inactive", 400, active=False)
        group = Organization.objects.create(
            name="Eligibility Group",
            slug="eligibility-group",
            short_name="Eligibility",
            registrant=leader,
        )
        group.members.add(leader, second, unlisted, inactive)
        rank_helpers = (get_rating_rank, get_points_rank, get_contribution_rank)
        widgets = (
            get_top_rating_profile,
            get_top_score_profile,
            get_top_contribution_profile,
        )

        def assert_widgets(expected):
            for widget in widgets:
                for scope in (None, group.pk):
                    self.assertEqual([p.pk for p in widget(scope)], expected)

        def assert_standings(rank, expected):
            for rank_helper in rank_helpers:
                self.assertEqual(rank_helper(second), rank)
                self.assertIsNone(rank_helper(unlisted))
                self.assertIsNone(rank_helper(inactive))
                if leader.pk not in expected:
                    self.assertIsNone(rank_helper(leader))
            assert_widgets(expected)

        assert_standings(2, [leader.pk, second.pk])
        with self.assertNumQueries(0):
            assert_widgets([leader.pk, second.pk])

        leader.user.is_active = False
        leader.user.save(update_fields=["is_active"])
        assert_standings(1, [second.pk])
        response = self.client.get(reverse("user_list"), {"order": "-rating"})
        self.assertEqual(response.context["users"], [(1, second)])

        unlisted.user.is_active = True
        unlisted.user.save(update_fields=["is_active"])
        unlisted.refresh_from_db()
        self.assertTrue(unlisted.is_unlisted)
        assert_standings(1, [second.pk])

        leader.user.is_active = True
        leader.user.save()
        assert_standings(2, [leader.pk, second.pk])

        leader.is_unlisted = True
        leader.save(update_fields=["is_unlisted"])
        assert_standings(1, [second.pk])
