"""Readable, recoverable tool activity shared by history and live events."""

import json
import re

from urllib.parse import urlsplit

from django.urls import reverse
from django.utils.translation import gettext as _


def tool_labels():
    return {
        "bash": (_("Run command"), "terminal"),
        "read": (_("Read file"), "file-lines"),
        "write": (_("Write file"), "file-code"),
        "edit": (_("Edit file"), "pencil"),
        "ls": (_("List files"), "folder"),
        "find": (_("Find files"), "search"),
        "grep": (_("Search files"), "search"),
        "get_context": (_("Read workspace context"), "info-circle"),
        "list_organizations": (_("Read organizations"), "users"),
        "list_drafts": (_("Find workspace drafts"), "folder"),
        "check_judging_budget": (_("Check judging budget"), "clock"),
        "get_authoring_guide": (_("Read authoring guide"), "book"),
        "get_test_data_docs": (_("Read test data instructions"), "book"),
        "list_problem_types": (_("Read problem tags"), "tags"),
        "search_site": (_("Search site"), "search"),
        "search_problems": (_("Search problems"), "search"),
        "semantic_search": (_("Search similar problems"), "search"),
        "web_search": (_("Search the web"), "globe"),
        "research_web": (_("Search the web"), "globe"),
        "read_site": (_("Read site content"), "file-lines"),
        "read_problem_review": (_("Read site content"), "comments"),
        "download_file": (_("Download file"), "download"),
        "save_problem": (_("Save problem"), "code"),
        "save_problem_files": (_("Save problem"), "code"),
        "update_problem_statement": (_("Save problem"), "file-pen"),
        "submit_solution": (_("Submit solution"), "paper-plane"),
        "rejudge": (_("Rejudge submission"), "repeat"),
        "validate_problem": (_("Validate test data"), "square-check"),
        "review_problem": (_("Review problem"), "square-check"),
        "review_statement": (_("Review statement"), "file-lines"),
        "check_statement_format": (_("Check statement format"), "file-lines"),
        "get_test_data_config": (_("Read test data configuration"), "list"),
        "auto_tag_problem": (_("Tag problem"), "tags"),
        "execution_status": (_("Check judging progress"), "clock"),
        "judge_status": (_("Check judge availability"), "heartbeat"),
        "mark_ready": (_("Mark problem ready"), "circle-check"),
        "save_contest": (_("Save contest"), "trophy"),
        "save_post": (_("Save private post"), "pen-to-square"),
        "propose_post": (_("Propose post"), "pen-to-square"),
        "upload_problem_attachment": (_("Attach problem file"), "paperclip"),
        "upload_image": (_("Upload image"), "image"),
        "list_problem_attachments": (_("List problem attachments"), "paperclip"),
        "update_problem_attachment": (_("Update problem attachment"), "paperclip"),
    }


def state_label(state):
    return {
        "running": _("Running"),
        "completed": _("Done"),
        "failed": _("Failed"),
        "interrupted": _("Interrupted"),
    }[state]


def positive_id(value):
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def site_url(value):
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("//")
    ):
        return None
    if "\\" in value or any(ord(char) < 32 for char in value):
        return None
    parsed = urlsplit(value)
    return value if not parsed.scheme and not parsed.netloc else None


def result_presentation(name, result, args):
    links, summaries = [], []
    if not isinstance(result, dict):
        return summaries, links
    if name == "check_judging_budget":
        summaries.append(
            _("%(total)s/%(limit)s seconds")
            % {
                "total": result.get("total_seconds", ""),
                "limit": result.get("approved_limit_seconds", ""),
            }
        )
        approval_url = site_url(result.get("approval_url"))
        if (
            result.get("requires_approval")
            and approval_url
            and re.match(r"^/agent/goal/\d+/judging-budget/", approval_url)
        ):
            links.append({"label": _("Approve higher budget"), "url": approval_url})
    if name in ("read", "write", "edit", "bash", "ls", "find", "grep"):
        content = result.get("content")
        if isinstance(content, list):
            text = next(
                (
                    item.get("text")
                    for item in content
                    if isinstance(item, dict)
                    and item.get("type") == "text"
                    and isinstance(item.get("text"), str)
                ),
                "",
            )
            text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", text)
            line = next(
                (line.strip() for line in text.splitlines() if line.strip()), ""
            )
            if line:
                summaries.append(line[:140])
    submission_id = positive_id(result.get("submission_id"))
    if submission_id:
        links.append(
            {
                "label": _("Submission #%(id)s") % {"id": submission_id},
                "url": reverse("submission_status", args=[submission_id]),
            }
        )
    code = result.get("code") or args.get("code")
    if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9]{2,19}", code):
        links.append(
            {
                "label": _("Problem %(code)s") % {"code": code},
                "url": reverse("problem_detail", args=[code]),
            }
        )
        if positive_id(result.get("review_id")):
            links.append(
                {
                    "label": _("Review #%(id)s") % {"id": result["review_id"]},
                    "url": reverse("problem_review_dashboard", args=[code]),
                }
            )
        if positive_id(result.get("validation_id")):
            links.append(
                {"label": _("Test data"), "url": reverse("problem_data", args=[code])}
            )
    if name == "save_contest":
        key = result.get("key")
        if isinstance(key, str) and re.fullmatch(r"\w{1,100}", key):
            links.append(
                {
                    "label": _("Contest %(key)s") % {"key": key},
                    "url": reverse("contest_view", args=[key]),
                }
            )
        summaries.append(_("Hidden contest"))
    if name == "save_post" and positive_id(result.get("id")):
        post_id = result["id"]
        url = site_url(result.get("url"))
        if not url or not url.startswith("/post/%s-" % post_id):
            url = reverse("blog_post", args=[post_id, ""])
        links.append({"label": _("Post #%(id)s") % {"id": post_id}, "url": url})
        summaries.append(_("Private post"))
    if name == "upload_image":
        url = result.get("url")
        if isinstance(url, str) and not any(ord(c) < 32 or c == "\\" for c in url):
            parsed = urlsplit(url)
            if site_url(url) or (
                parsed.scheme == "https"
                and parsed.netloc
                and not parsed.username
                and not parsed.password
            ):
                links.append(
                    {
                        "label": str(result.get("filename") or _("Image"))[:100],
                        "url": url,
                    }
                )
        width, height = positive_id(result.get("width")), positive_id(
            result.get("height")
        )
        if width and height:
            summaries.append("%s × %s px" % (width, height))
    attachment = result.get("attachment")
    if isinstance(attachment, dict) and site_url(attachment.get("url")):
        links.append(
            {
                "label": str(attachment.get("filename") or _("Attachment"))[:100],
                "url": site_url(attachment["url"]),
            }
        )
    if name in ("save_problem", "save_problem_files"):
        summaries.append(_("Private problem"))
        if isinstance(result.get("case_count"), int):
            summaries.append(
                _("%(count)s test cases") % {"count": result["case_count"]}
            )
    if name in ("submit_solution", "rejudge") and submission_id:
        summaries.append(_("Queued for judging"))
    verdict = result.get("result")
    if verdict in ("AC", "WA", "TLE", "MLE", "RTE", "OLE", "IR", "CE", "IE", "SC"):
        summaries.append(_("Verdict: %(result)s") % {"result": verdict})
        if isinstance(result.get("points"), (int, float)) and isinstance(
            result.get("case_total"), (int, float)
        ):
            summaries.append(
                _("%(points)s/%(total)s points")
                % {"points": result["points"], "total": result["case_total"]}
            )
    elif isinstance(result.get("status"), str) and name == "execution_status":
        summaries.append(_("Status: %(status)s") % {"status": result["status"][:30]})
    if isinstance(result.get("total_cases"), int) and isinstance(
        result.get("failed_count"), int
    ):
        summaries.append(
            _("%(failed)s/%(total)s test cases failed")
            % {"failed": result["failed_count"], "total": result["total_cases"]}
        )
    for field, label in (
        ("validation_id", _("Validation #%(id)s")),
        ("review_id", _("Review #%(id)s")),
        ("execution_id", _("Execution #%(id)s")),
    ):
        if positive_id(result.get(field)):
            summaries.append(label % {"id": result[field]})
    if result.get("ready") is True:
        summaries.append(_("Ready for selection"))
    if result.get("stale") is True:
        summaries.append(_("Results belong to an earlier revision"))
    if isinstance(result.get("error"), str) and result["error"]:
        summaries.append(" ".join(result["error"].split())[:160])
    return summaries, links


def tool_activity(event):
    try:
        payload = json.loads(event["content"])
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    name = payload.get("tool") or payload.get("name") or ""
    if not isinstance(name, str):
        name = ""
    call_id = payload.get("tool_call_id") or payload.get("request_id")
    legacy = not isinstance(call_id, str) or not call_id
    if legacy:
        call_id = "event-%s" % event["id"]
    result = payload.get("result")
    if isinstance(result, dict) and isinstance(result.get("details"), dict):
        result = result["details"].get("result", result["details"])
    failed = bool(payload.get("is_error")) or (
        isinstance(result, dict) and bool(result.get("error"))
    )
    state = (
        "running"
        if event["kind"] == "tool_start"
        else ("failed" if failed else "completed")
    )
    label, icon = tool_labels().get(name, (_("Tool activity"), "cog"))
    completed_label = {
        "submit_solution": _("Submitted"),
        "rejudge": _("Queued"),
        "save_problem": _("Saved"),
        "save_contest": _("Saved"),
        "save_post": _("Saved"),
    }.get(name, state_label("completed"))
    args = payload.get("arguments")
    args = args if isinstance(args, dict) else {}
    summaries, links = result_presentation(name, result, args)
    context = next(
        (
            args[key]
            for key in ("code", "path", "command", "query", "key", "filename")
            if isinstance(args.get(key), str) and args[key]
        ),
        "",
    )
    operation_key = ""
    if isinstance(result, dict):
        for field in ("submission_id", "validation_id", "review_id", "execution_id"):
            if positive_id(result.get(field)):
                operation_key = "%s:%s:%s" % (name, field, result[field])
                break
    return {
        "key": call_id[:100],
        "name": name,
        "label": label,
        "icon": icon,
        "state": state,
        "phase": (
            0
            if event["kind"] == "tool_start"
            else (2 if event["kind"] == "execution" else 1)
        ),
        "state_label": completed_label if state == "completed" else state_label(state),
        "context": " ".join(str(context).split())[:140],
        "summary": " · ".join(summaries),
        "links": links,
        "legacy": legacy,
        "operation_key": operation_key,
    }


def activity_timeline(events, status):
    timeline, calls, operations = [], {}, {}
    for event in events:
        if event["kind"] == "assistant":
            timeline.append(event)
            continue
        activity = dict(event["activity"])
        # Older Pi completion records omitted the call ID. A returned job ID
        # uniquely identifies submissions/checks and can recover their pairing.
        operation_key = activity["operation_key"]
        if activity["legacy"] and operation_key in operations:
            activity["key"] = operations[operation_key]
        elif not activity["legacy"] and operation_key:
            operations[operation_key] = activity["key"]
        item = calls.get(activity["key"])
        if item is None:
            item = {"kind": "activity", "activity": dict(activity), "details": []}
            calls[activity["key"]] = item
            timeline.append(item)
        elif activity["phase"] >= item["activity"]["phase"]:
            previous = item["activity"]
            previous.update(
                activity,
                context=activity["context"] or previous["context"],
                summary=activity["summary"] or previous["summary"],
                links=activity["links"] or previous["links"],
            )
        item["details"].append(event)
    if status not in ("queued", "running"):
        for item in calls.values():
            if item["activity"]["state"] == "running":
                item["activity"].update(
                    state="interrupted", state_label=state_label("interrupted")
                )
    return timeline
