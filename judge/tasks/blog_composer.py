"""Compatibility adapter: existing composer approval UI, new Pi runtime."""

import json
import logging
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils.translation import gettext as _

from celery import shared_task

from agent.models import AgentGoal, AgentRun
from agent.runtime import run_agent_runtime
from agent.scheduling import make_run
from judge.blog_composer.cache import get_session, save_proposal, save_session
from judge.markdown import markdown
from judge.models import BlogPost, Organization

logger = logging.getLogger(__name__)


@shared_task(bind=True)
def compose_blog_task(
    self, user_id, post_id, feedback, organization_id, initial_title, author_username=""
):
    """No site writes until the existing composer approval endpoint is used."""
    try:
        owner = get_user_model().objects.get(
            id=user_id, is_superuser=True, is_active=True
        )
        # The organization cache contains display fields, not is_community.
        if not Organization.objects.filter(
            id=organization_id, is_community=True
        ).exists():
            return {"success": False}
        session = get_session(user_id, post_id)
        current = session.get("proposal")
        if post_id and not current:
            post = BlogPost.objects.get(id=post_id)
            current = {
                "title": post.title,
                "summary": post.summary,
                "content": post.content,
            }
        session["settings"] = {
            "organization_id": organization_id,
            "initial_title": initial_title,
            "author_username": author_username,
        }
        session["messages"].append(
            {"role": "user", "content": feedback, "timestamp": int(time.time())}
        )
        goal = AgentGoal.objects.create(
            owner=owner,
            organization_id=organization_id,
            title=(initial_title or (current or {}).get("title") or "Blog proposal")[
                :150
            ],
            prompt=feedback,
            model=getattr(settings, "AGENT_MODEL_BOT", "Gemini-3-Flash"),
        )
        prompt = (
            "Write a Vietnamese organization blog proposal for human approval. Use research tools as needed and finish with propose_post. Guidance:\n"
            + feedback
            + "\nTitle:\n"
            + initial_title
            + "\nCurrent draft:\n"
            + json.dumps(current, ensure_ascii=False)
        )
        run = make_run(goal.id, prompt, purpose="composer")
        self.update_state(
            state="PROGRESS",
            meta={"stage": _("Preparing the proposal"), "done": 0, "total": 1},
        )
        if not run_agent_runtime(run.id):
            return {"success": False}
        run = AgentRun.objects.get(id=run.id)
        payload = run.result.get("proposal")
        if not payload:
            return {"success": False}
        payload["rendered_content"] = str(markdown(payload["content"], lazy_load=False))
        proposal = save_proposal(user_id, post_id, payload, session=session)
        message = _("A draft proposal is ready for review.")
        session["messages"].append(
            {"role": "assistant", "content": message, "timestamp": int(time.time())}
        )
        save_session(user_id, post_id, session)
        goal.state = "complete"
        goal.save(update_fields=["state"])
        return {"success": True, "message": message, "proposal": proposal}
    except Exception:
        logger.exception("Agent blog composer failed for user %s", user_id)
        return {"success": False}
