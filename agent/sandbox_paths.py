"""Stable, private thread paths inside the shared container."""


def thread_root(goal_id):
    return "/workspaces/t%d" % int(goal_id)


def workspace(goal_id):
    return thread_root(goal_id) + "/work"


def attachments(goal_id):
    return thread_root(goal_id) + "/attachments"


def skills(goal_id):
    return thread_root(goal_id) + "/skills"


def session(goal_id):
    return thread_root(goal_id) + "/session/conversation/session.jsonl"


def rewrite_paths(content, goal_id):
    return (
        content.replace("/workspace", workspace(goal_id))
        .replace("/attachments", attachments(goal_id))
        .replace("/opt/agent/skills", skills(goal_id))
        .replace("/tmp", thread_root(goal_id) + "/tmp")
    )
