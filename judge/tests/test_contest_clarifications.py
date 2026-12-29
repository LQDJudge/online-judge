from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from judge.models import (
    Contest,
    ContestParticipation,
    ContestProblem,
    ContestProblemClarification,
    Language,
    Problem,
    ProblemGroup,
    Profile,
    Ticket,
    TicketMessage,
)


class ContestClarificationVisibilityTest(TestCase):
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
        cls.group, _ = ProblemGroup.objects.get_or_create(
            name="clarifications", defaults={"full_name": "Clarifications"}
        )

    def setUp(self):
        # The test database can reuse contest and user ids between roles.
        cache.clear()
        self.addCleanup(cache.clear)
        self.participant = self._profile("clar_participant")
        self.outsider = self._profile("clar_outsider")
        self.author = self._profile("clar_author")

        now = timezone.now()
        self.contest = Contest.objects.create(
            key="clarcontest",
            name="Clarification Contest",
            start_time=now - timezone.timedelta(minutes=10),
            end_time=now + timezone.timedelta(hours=1),
            is_visible=True,
            is_rated=True,
            use_clarifications=True,
        )
        self.contest.authors.add(self.author)

        self.problem = Problem.objects.create(
            code="clarproblem",
            name="Clarification Problem",
            description="Statement",
            group=self.group,
            time_limit=1.0,
            memory_limit=65536,
            points=100,
            is_public=False,
        )
        self.contest_problem = ContestProblem.objects.create(
            contest=self.contest,
            problem=self.problem,
            points=100,
            order=0,
        )
        self.secret = "reserve problem announcement should stay private"
        ContestProblemClarification.objects.create(
            contest=self.contest,
            problem=self.contest_problem,
            description=self.secret,
        )
        self.participation = ContestParticipation.objects.create(
            contest=self.contest,
            user=self.participant,
            virtual=ContestParticipation.LIVE,
        )
        self.participant.current_contest = self.participation
        self.participant.save(update_fields=["current_contest"])

    def _profile(self, username):
        user = User.objects.create_user(username, f"{username}@example.com", "pw")
        profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": self.language}
        )
        return profile

    def _problems_url(self):
        return reverse("contest_problems", args=[self.contest.key])

    def _updates_url(self):
        return reverse("contest_updates", args=[self.contest.key])

    def _ajax_url(self):
        return reverse("contest_clarification_ajax", args=[self.contest.key])

    def test_problems_tab_hides_clarifications_from_non_participant(self):
        self.client.force_login(self.outsider.user)

        response = self.client.get(self._problems_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.secret)
        self.assertNotContains(response, "/clarification/ajax")
        self.assertEqual(self.client.get(self._updates_url()).status_code, 403)

    def test_ajax_hides_clarifications_from_non_participant(self):
        self.client.force_login(self.outsider.user)

        response = self.client.get(self._ajax_url())

        self.assertEqual(response.status_code, 403)
        self.assertNotIn(self.secret, response.content.decode())

    def test_active_participant_can_see_clarifications(self):
        self.client.force_login(self.participant.user)

        problems_response = self.client.get(self._problems_url())
        ajax_response = self.client.get(self._ajax_url())

        self.assertNotContains(problems_response, self.secret)
        self.assertContains(problems_response, self._updates_url())
        self.assertContains(self.client.get(self._updates_url()), self.secret)
        self.assertContains(problems_response, "/clarification/ajax")
        self.assertContains(ajax_response, self.secret)
        ajax_data = ajax_response.json()[0]
        self.assertFalse(ajax_data["contest_wide"])
        self.assertEqual(ajax_data["problem__name"], "Clarification Problem")
        self.assertIn("Clarification Problem", ajax_data["target_label"])

    def test_ajax_empty_poll_returns_no_clarifications(self):
        ContestProblemClarification.objects.filter(description=self.secret).update(
            date=timezone.now() - timezone.timedelta(minutes=2)
        )
        self.client.force_login(self.participant.user)

        response = self.client.get(self._ajax_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_latest_poll_survives_a_delayed_tab_and_respects_visibility(self):
        notice = ContestProblemClarification.objects.get(description=self.secret)
        ContestProblemClarification.objects.filter(pk=notice.pk).update(
            date=timezone.now() - timezone.timedelta(days=1)
        )
        url = self._ajax_url() + "?latest=1"
        self.client.force_login(self.participant.user)
        self.assertEqual(self.client.get(url).json(), {"latest": notice.pk})
        update = ContestProblemClarification.objects.create(
            contest=self.contest, description="Contest-wide correction"
        )
        self.assertEqual(self.client.get(url).json(), {"latest": update.pk})
        self.client.force_login(self.outsider.user)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_contest_author_can_see_clarifications_without_joining(self):
        self.client.force_login(self.author.user)

        problems_response = self.client.get(self._problems_url())
        ajax_response = self.client.get(self._ajax_url())

        self.assertNotContains(problems_response, self.secret)
        self.assertContains(problems_response, self._updates_url())
        self.assertContains(self.client.get(self._updates_url()), self.secret)
        self.assertContains(problems_response, "/clarification/ajax")
        self.assertContains(ajax_response, self.secret)

    def test_publishing_requires_manager_even_on_direct_post(self):
        url = reverse("new_contest_clarification", args=[self.contest.key])
        data = {"body": "Published correction", "problem": self.problem.code}
        self.client.force_login(self.participant.user)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertNotContains(self.client.get(self._updates_url()), data["body"])

        self.client.force_login(self.author.user)
        self.assertRedirects(self.client.post(url, data), self._updates_url())
        self.client.force_login(self.participant.user)
        self.assertContains(self.client.get(self._updates_url()), data["body"])

    def test_disabled_updates_have_no_read_or_write_endpoint(self):
        self.contest.use_clarifications = False
        self.contest.save()
        self.client.force_login(self.author.user)
        self.assertEqual(self.client.get(self._updates_url()).status_code, 403)
        self.assertEqual(self.client.get(self._ajax_url()).status_code, 403)
        url = reverse("new_contest_clarification", args=[self.contest.key])
        self.assertEqual(
            self.client.post(url, {"body": "No", "problem": "__contest__"}).status_code,
            403,
        )

    @patch("judge.views.ticket.event.real", False)
    @patch("judge.views.ticket.add_ticket_notifications")
    def test_private_question_uses_existing_ticket_flow(self, notify):
        self.client.force_login(self.participant.user)
        self.problem.authors.add(self.author)
        url = reverse("new_problem_ticket", args=[self.problem.code])
        data = {"title": "Input size", "body": "Is the upper bound inclusive?"}
        response = self.client.post(
            url, data, headers={"X-Requested-With": "TicketDialog"}
        )
        self.assertEqual(response.status_code, 201)
        ticket = self.problem.tickets.get()
        self.assertEqual(ticket.user, self.participant)
        self.assertEqual(ticket.messages.get().body, data["body"])
        self.assertEqual(list(ticket.assignees.all()), [self.author])
        link = reverse("ticket", args=[ticket.pk])
        self.assertEqual(response.json(), {"url": link})
        notify.assert_called_once()
        self.assertNotContains(self.client.get(self._updates_url()), data["body"])

        # The standalone form still opens the thread after a normal POST.
        response = self.client.post(
            url, {"title": "Limits", "body": "Another question"}
        )
        other = self.problem.tickets.get(title="Limits")
        self.assertRedirects(
            response, reverse("ticket", args=[other.pk]), fetch_redirect_response=False
        )

    def test_question_dialog_rejects_invalid_and_muted_submissions(self):
        self.client.force_login(self.participant.user)
        page = reverse("problem_detail", args=[self.problem.code])
        url = reverse("new_problem_ticket", args=[self.problem.code])
        headers = {"X-Requested-With": "TicketDialog"}
        self.assertContains(self.client.get(page), 'id="problem-question"')
        response = self.client.post(
            url, {"title": " ", "body": "Question"}, headers=headers
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("title", response.json()["errors"])
        self.participant.mute = True
        self.participant.save(update_fields=["mute"])
        self.assertNotContains(self.client.get(page), 'id="problem-question"')
        response = self.client.post(
            url, {"title": "Limits", "body": "Question"}, headers=headers
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("__all__", response.json()["errors"])
        self.assertFalse(self.problem.tickets.exists())

    def test_contest_ticket_queue_preserves_ticket_permissions_and_problem_scope(self):
        queue = reverse("ticket_list") + "?contest=" + self.contest.key
        ticket = Ticket.objects.create(
            user=self.participant, linked_item=self.problem, title="Private question"
        )
        TicketMessage.objects.create(
            user=self.participant, ticket=ticket, body="Private text"
        )
        thread = reverse("ticket", args=[ticket.pk]) + "?contest=" + self.contest.key
        self.client.force_login(self.participant.user)
        self.assertEqual(self.client.get(queue).status_code, 403)
        self.client.force_login(self.author.user)
        self.assertNotContains(self.client.get(queue), ticket.title)
        self.assertEqual(self.client.get(thread).status_code, 403)
        ticket.assignees.add(self.author)
        self.assertContains(self.client.get(queue), ticket.title)
        self.assertContains(self.client.get(thread), "Private text")
        ajax = reverse("ticket_ajax")
        params = {"id": ticket.pk, "contest": self.contest.key}
        self.assertIn(thread, self.client.get(ajax, params).json()["row"])

        self.contest_problem.delete()
        self.assertContains(self.client.get(reverse("ticket_list")), ticket.title)
        self.assertNotContains(self.client.get(queue), ticket.title)
        self.assertEqual(self.client.get(ajax, params).status_code, 404)
        self.assertEqual(self.client.post(thread, {"body": "Reply"}).status_code, 404)
        self.assertEqual(ticket.messages.count(), 1)

    @patch("judge.views.ticket.event.real", False)
    def test_inbox_shares_replies_and_selective_read_receipts_with_full_ticket(self):
        self.problem.authors.add(self.author)
        self.client.force_login(self.participant.user)
        self.client.post(
            reverse("new_problem_ticket", args=[self.problem.code]),
            {"title": "Arrays", "body": "Can the array be empty?"},
        )
        ticket = self.problem.tickets.get()
        url = reverse("contest_my_tickets", args=[self.contest.key])
        thread = f"{url}?ticket={ticket.pk}"
        self.assertContains(self.client.get(self._problems_url()), 'id="my-tickets"')
        self.assertIn("Awaiting reply", self.client.get(url).json()["html"])

        self.client.force_login(self.author.user)
        full = reverse("ticket", args=[ticket.pk])
        self.client.post(full, {"body": "**Non-empty** only."})
        self.client.force_login(self.participant.user)
        poll = self._ajax_url() + "?latest=1&tickets=1"
        first = self.client.get(poll).json()["replies"]
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["ticket"], ticket.pk)
        self.assertEqual(first[0]["problem"], self.problem.pk)
        self.assertEqual(first[0]["message"], ticket.messages.last().pk)
        self.assertIn("New reply", self.client.get(url).json()["html"])
        data = self.client.get(thread).json()
        self.assertIn("<strong>Non-empty</strong>", data["html"])
        self.assertEqual(data["replies"], first)

        # Only acknowledge the message that was rendered. A later reply survives.
        self.client.force_login(self.author.user)
        self.client.post(full, {"body": "At least one element."})
        self.client.force_login(self.participant.user)
        self.client.post(
            reverse("notification_mark_read"), {"notification_ids[]": [first[0]["id"]]}
        )
        remaining = self.client.get(poll).json()["replies"]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["message"], ticket.messages.last().pk)
        self.assertEqual(self.client.post(thread, {"body": " "}).status_code, 400)
        self.assertIn(
            "Thanks!", self.client.post(thread, {"body": "Thanks!"}).json()["html"]
        )
        self.assertEqual(ticket.messages.count(), 4)
        self.client.force_login(self.author.user)
        self.assertContains(self.client.get(full), "Thanks!")

    def test_inbox_is_scoped_to_the_live_owner_and_active_problem_set(self):
        url = reverse("contest_my_tickets", args=[self.contest.key])
        self.client.force_login(self.participant.user)
        old = Ticket.objects.create(
            user=self.participant, linked_item=self.problem, title="Earlier"
        )
        Ticket.objects.filter(pk=old.pk).update(
            time=self.participation.real_start - timezone.timedelta(days=1)
        )
        other = Ticket.objects.create(
            user=self.outsider, linked_item=self.problem, title="Someone else"
        )
        other.assignees.add(self.participant)
        outside = Ticket.objects.create(
            user=self.participant, linked_item=self.contest, title="Other object"
        )
        for ticket in (old, other, outside):
            thread = f"{url}?ticket={ticket.pk}"
            self.assertNotIn(ticket.title, self.client.get(url).json()["html"])
            self.assertEqual(self.client.get(thread).status_code, 404)
            self.assertEqual(
                self.client.post(thread, {"body": "Reply"}).status_code, 404
            )
        own = Ticket.objects.create(
            user=self.participant, linked_item=self.problem, title="Mine", is_open=False
        )
        thread = f"{url}?ticket={own.pk}"
        self.assertIn("Closed", self.client.get(thread).json()["html"])
        self.assertEqual(self.client.post(thread, {"body": "Reply"}).status_code, 403)
        self.contest_problem.delete()
        self.assertEqual(self.client.get(thread).status_code, 404)
        self.client.force_login(self.author.user)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotIn(
            "replies",
            self.client.get(self._ajax_url(), {"latest": 1, "tickets": 1}).json(),
        )

    def test_inbox_respects_disabled_questions_and_muted_participants(self):
        url = reverse("contest_my_tickets", args=[self.contest.key])
        self.client.force_login(self.participant.user)
        self.assertIn("No questions yet", self.client.get(url).json()["html"])
        question = Ticket.objects.create(
            user=self.participant, linked_item=self.problem, title="Question"
        )
        thread = f"{url}?ticket={question.pk}"
        self.participant.mute = True
        self.participant.save(update_fields=["mute"])
        self.assertNotIn("data-reply", self.client.get(thread).json()["html"])
        self.assertEqual(self.client.post(thread, {"body": "Reply"}).status_code, 403)
        self.assertFalse(question.messages.exists())

        self.contest.use_clarifications = False
        self.contest.save()
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.client.get(self._problems_url()), 'id="my-tickets"')
