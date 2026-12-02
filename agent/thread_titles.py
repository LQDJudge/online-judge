"""Generate concise conversation names without overwriting human edits."""

import json
import re

from django.conf import settings
from django.utils import timezone

from agent.models import AgentGoal
from agent.prompts import read_skill_instructions
from agent.realtime import publish
from llm_service.config import get_config
from llm_service.llm_api import LLMService


def generate_title(goal_id, expected_title):
    eligible = AgentGoal.objects.filter(
        id=goal_id,
        is_chat=True,
        title=expected_title,
        owner__is_active=True,
        owner__is_superuser=True,
    ).exclude(state="deleted")
    goal = eligible.first()
    if goal is None:
        return None
    config = get_config()
    service = LLMService(
        api_key=config.api_key,
        bot_name=getattr(
            settings, "AGENT_TITLE_MODEL", config.get_bot_name_for_tagging()
        ),
        timeout=60,
        feature="agent_thread_title",
        user_id=goal.owner_id,
        metadata={"goal_id": goal.id},
    )
    instructions = read_skill_instructions("agent-workflow/references/chat-title.md")
    # Some Poe bots ignore system messages, so include the naming task in the
    # user message too and quote the original request as topic data.
    result = service.call_llm(
        instructions
        + "\n\nFirst message (JSON string):\n"
        + json.dumps(goal.prompt[:4000], ensure_ascii=False)
        + "\n\nReturn only the chat title:",
        system_prompt=instructions,
    )
    if not result or not result.strip():
        return None
    title = result.strip().splitlines()[0].strip("`\"'“” ")
    title = re.sub(r"^(?:title|tiêu đề)\s*:\s*", "", title, flags=re.IGNORECASE)
    title = " ".join(title.split()[:7])
    if len(title) > 60:
        title = title[:60].rsplit(" ", 1)[0] or title[:60]
    if not title:
        return None
    # A user may rename the thread while the model is generating its title.
    if not eligible.update(title=title, updated_at=timezone.now()):
        return None
    publish(goal_id, {"type": "agent_thread_title", "title": title})
    return title
