import uuid
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from agent.models import AgentGoal
from agent.scheduling import make_run
from agent.thread_titles import generate_title
from judge.models import Language, Profile


@override_settings(AGENT_ENABLED=True, AGENT_WEBSOCKET_ENABLED=False)
class ThreadTitleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_superuser(
            "thread-title", "title@example.com", "pw"
        )
        language, _ = Language.objects.get_or_create(
            key="CPP17", defaults={"name": "C++17", "short_name": "C++17"}
        )
        Profile.objects.get_or_create(user=self.owner, defaults={"language": language})
        self.prompt = "Tạo một bài tập đồ thị với lời giải, trình sinh và bộ kiểm thử."
        self.goal = AgentGoal.objects.create(
            owner=self.owner, is_chat=True, prompt=self.prompt, title=self.prompt[:70]
        )

    @patch("agent.thread_titles.publish")
    @patch("agent.thread_titles.LLMService")
    def test_generated_title_is_short_persisted_and_published(self, service, publish):
        service.return_value.call_llm.return_value = (
            '"Bài tập đồ thị"\nExtra explanation'
        )
        self.assertEqual(
            generate_title(self.goal.id, self.goal.title), "Bài tập đồ thị"
        )
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.title, "Bài tập đồ thị")
        publish.assert_called_once_with(
            self.goal.id, {"type": "agent_thread_title", "title": "Bài tập đồ thị"}
        )
        self.assertEqual(service.call_args.kwargs["user_id"], self.owner.id)
        run = make_run(self.goal.id)
        self.client.force_login(self.owner)
        self.assertEqual(
            self.client.get(reverse("agent:events", args=[run.id])).json()[
                "goal_title"
            ],
            self.goal.title,
        )

    @patch("agent.thread_titles.LLMService")
    def test_existing_human_title_or_ineligible_owner_skips_model(self, service):
        old_title = self.goal.title
        self.goal.title = "My own name"
        self.goal.save(update_fields=["title"])
        self.assertIsNone(generate_title(self.goal.id, old_title))
        self.owner.is_superuser = False
        self.owner.save(update_fields=["is_superuser"])
        self.assertIsNone(generate_title(self.goal.id, self.goal.title))
        service.assert_not_called()

    @patch("agent.thread_titles.publish")
    @patch("agent.thread_titles.LLMService")
    def test_human_rename_during_generation_wins(self, service, publish):
        def rename(*args, **kwargs):
            AgentGoal.objects.filter(id=self.goal.id).update(title="Human edit")
            return "Generated name"

        service.return_value.call_llm.side_effect = rename
        self.assertIsNone(generate_title(self.goal.id, self.goal.title))
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.title, "Human edit")
        publish.assert_not_called()

    @patch("agent.thread_titles.publish")
    @patch("agent.thread_titles.LLMService")
    def test_failure_keeps_fallback_and_long_output_is_bounded(self, service, publish):
        service.return_value.call_llm.return_value = None
        self.assertIsNone(generate_title(self.goal.id, self.goal.title))
        publish.assert_not_called()
        service.return_value.call_llm.return_value = "Title: " + "Verylongword " * 20
        title = generate_title(self.goal.id, self.goal.title)
        self.assertLessEqual(len(title), 60)
        self.assertLessEqual(len(title.split()), 7)

    @patch("agent.views.queue_thread_title")
    @patch("agent.views.queue_run")
    def test_new_thread_queues_title_only_without_explicit_name(self, run, queue_title):
        run.return_value = SimpleNamespace(id=uuid.uuid4())
        self.client.force_login(self.owner)
        data = {
            "message": self.prompt,
            "model": "Claude-Opus-4.8",
            "review_model": "Claude-Opus-4.8",
            "max_tokens": 8192,
        }
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("agent:new_thread"), data, HTTP_ACCEPT="application/json"
            )
        self.assertEqual(response.status_code, 201)
        created = AgentGoal.objects.order_by("-id").first()
        queue_title.assert_called_once_with(created.id, created.title)
        queue_title.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("agent:new_thread"),
                {**data, "title": "My name"},
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 201)
        queue_title.assert_not_called()
