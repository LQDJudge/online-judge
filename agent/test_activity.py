import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from django.urls import reverse

from agent.activity import activity_timeline
from agent.realtime import serialize_event
from agent.runtime import record_tool_activity


def event(event_id, kind, **payload):
    return serialize_event(
        {
            "id": event_id,
            "kind": kind,
            "message_key": "",
            "content": json.dumps(payload),
        }
    )


class ToolActivityTests(SimpleTestCase):
    def test_uploaded_image_activity_has_dimensions_and_storage_link(self):
        for url in (
            "/media/pagedown-uploads/random/diagram.png",
            "https://cdn.example.test/pagedown-uploads/random/diagram.png",
        ):
            item = event(
                1,
                "tool",
                name="upload_image",
                result={
                    "url": url,
                    "filename": "diagram.png",
                    "width": 827,
                    "height": 632,
                },
            )["activity"]
            self.assertEqual(item["icon"], "image")
            self.assertEqual(item["links"], [{"label": "diagram.png", "url": url}])
            self.assertIn("827 × 632 px", item["summary"])
        for url in (
            "javascript:alert(1)",
            "//evil.test/file",
            "https://user:password@cdn.test/file",
            "https://cdn.test/\\file",
        ):
            item = event(1, "tool", name="upload_image", result={"url": url})[
                "activity"
            ]
            self.assertEqual(item["links"], [])

    def test_legacy_submission_completion_pairs_by_immutable_submission_id(self):
        site = event(
            1,
            "tool",
            name="submit_solution",
            request_id="call",
            result={"submission_id": 42},
        )
        end = event(
            2,
            "execution",
            tool="submit_solution",
            result={"details": {"result": {"submission_id": 42}}},
        )
        other = event(
            3,
            "tool",
            name="submit_solution",
            request_id="next",
            result={"submission_id": 43},
        )
        timeline = activity_timeline([site, end, other], "succeeded")
        self.assertEqual(len(timeline), 2)
        self.assertEqual(len(timeline[0]["details"]), 2)
        self.assertEqual(timeline[0]["activity"]["key"], "call")

    def test_submission_and_verdict_summary_use_real_ids_and_site_routes(self):
        item = event(
            1,
            "tool",
            name="submit_solution",
            request_id="submit",
            result={"submission_id": 42, "execution_id": 7, "status": "QU"},
        )["activity"]
        self.assertEqual(
            item["links"][0]["url"], reverse("submission_status", args=[42])
        )
        self.assertIn("42", item["links"][0]["label"])
        self.assertIn("7", item["summary"])
        done = event(
            2,
            "execution",
            tool="execution_status",
            tool_call_id="check",
            result={
                "details": {
                    "result": {
                        "submission_id": 42,
                        "code": "graph123",
                        "result": "AC",
                        "points": 100,
                        "case_total": 100,
                    }
                }
            },
        )["activity"]
        self.assertEqual(len(done["links"]), 2)
        self.assertIn("AC", done["summary"])
        self.assertIn("100/100", done["summary"])

    def test_problem_contest_post_and_attachment_results_have_safe_links(self):
        cases = [
            (
                "save_problem",
                {"code": "graph123", "case_count": 20},
                "/problem/graph123",
            ),
            ("save_contest", {"id": 12, "key": "weekly12"}, "/contest/weekly12"),
            ("save_post", {"id": 12, "url": "/post/12-tutorial"}, "/post/12-tutorial"),
            (
                "upload_problem_attachment",
                {
                    "attachment": {
                        "filename": "starter.cpp",
                        "url": "/problem/graph123/attachment/12",
                    }
                },
                "/problem/graph123/attachment/12",
            ),
        ]
        for name, result, url in cases:
            with self.subTest(name=name):
                activity = event(1, "tool", name=name, result=result)["activity"]
                self.assertEqual(activity["links"][0]["url"], url)
        for url in (
            "javascript:alert(1)",
            "//evil.test/file",
            "/\\evil.test/file",
            "/file\nredirect",
        ):
            activity = event(
                1,
                "tool",
                name="upload_problem_attachment",
                result={"attachment": {"url": url}},
            )["activity"]
            self.assertEqual(activity["links"], [])

    def test_action_lifecycle_groups_site_result_and_runtime_completion(self):
        start = event(
            1,
            "tool_start",
            tool="submit_solution",
            tool_call_id="call-1",
            arguments={"code": "graph123"},
        )
        reply = event(2, "assistant", text="")
        site = event(
            3,
            "tool",
            name="submit_solution",
            request_id="call-1",
            result={"submission_id": 42, "status": "QU"},
        )
        end = event(
            4,
            "execution",
            tool="submit_solution",
            tool_call_id="call-1",
            is_error=False,
        )
        timeline = activity_timeline([start, reply, site, end], "running")
        self.assertEqual(len(timeline), 2)
        action = timeline[0]
        self.assertEqual(action["activity"]["state"], "completed")
        self.assertEqual(action["activity"]["name"], "submit_solution")
        self.assertEqual(len(action["details"]), 3)
        self.assertEqual(timeline[1]["kind"], "assistant")

    def test_late_start_and_site_success_cannot_replace_execution_failure(self):
        end = event(
            3, "execution", tool="save_problem", tool_call_id="same", is_error=True
        )
        start = event(1, "tool_start", tool="save_problem", tool_call_id="same")
        site = event(
            2, "tool", name="save_problem", request_id="same", result={"code": "abc"}
        )
        action = activity_timeline([end, start, site], "succeeded")[0]
        self.assertEqual(action["activity"]["state"], "failed")
        self.assertEqual(len(action["details"]), 3)

    def test_cancellation_interrupts_only_unfinished_actions(self):
        start = event(
            1,
            "tool_start",
            tool="bash",
            tool_call_id="compile",
            arguments={"command": "g++ solution.cpp"},
        )
        done = event(2, "execution", tool="read", tool_call_id="read", is_error=False)
        timeline = activity_timeline([start, done], "cancelled")
        self.assertEqual(
            [item["activity"]["state"] for item in timeline],
            ["interrupted", "completed"],
        )
        self.assertEqual(timeline[0]["activity"]["context"], "g++ solution.cpp")
        self.assertEqual(
            activity_timeline([start], "running")[0]["activity"]["state"], "running"
        )

    def test_legacy_malformed_unknown_and_untrusted_output_remain_safe_data(self):
        for content in (
            "not json",
            "[]",
            '{"tool": [1], "request_id": 9}',
            '{"name":"<script>alert(1)</script>"}',
        ):
            item = serialize_event({"id": 1, "kind": "tool", "content": content})
            self.assertEqual(item["activity"]["icon"], "cog")
            self.assertEqual(item["activity"]["key"], "event-1")
        failed = event(
            2,
            "tool",
            name="web_search",
            request_id="search",
            result={"error": "Provider failed"},
        )
        self.assertEqual(failed["activity"]["state"], "failed")

    @patch("agent.runtime.record_event")
    def test_runtime_records_start_and_end_with_same_id_and_bounded_valid_json(
        self, create
    ):
        run = SimpleNamespace(id="run")
        record_tool_activity(
            run,
            {
                "type": "tool_execution_start",
                "toolName": "write",
                "toolCallId": "call",
                "args": {"path": "/workspace/main.cpp", "content": "x" * 50000},
            },
        )
        first = create.call_args.kwargs
        self.assertEqual(first["kind"], "tool_start")
        self.assertEqual(json.loads(first["content"])["tool_call_id"], "call")
        self.assertLess(len(first["content"]), 24000)
        record_tool_activity(
            run,
            {
                "type": "tool_execution_end",
                "toolName": "write",
                "toolCallId": "call",
                "isError": False,
            },
        )
        last = create.call_args.kwargs
        self.assertEqual(last["kind"], "execution")
        self.assertEqual(json.loads(last["content"])["tool_call_id"], "call")
