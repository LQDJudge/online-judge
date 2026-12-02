"""Owner/problem-scoped import artifacts outside global temporary directories."""

import uuid
from pathlib import Path

from django.conf import settings

from agent.models import AgentRun


def result_root(user_id, problem_code):
    if Path(problem_code).name != problem_code or problem_code in (".", ".."):
        raise ValueError("Invalid problem code")
    return (
        Path(settings.AGENT_STATE_ROOT).resolve()
        / "imports"
        / ("u%d" % user_id)
        / problem_code
    )


def create_result_directory(user_id, problem_code, identifier=None):
    directory = result_root(user_id, problem_code) / str(identifier or uuid.uuid4())
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def validate_result_directory(directory, user_id, problem_code):
    root = result_root(user_id, problem_code)
    path = Path(directory).resolve()
    if path.parent != root or not path.is_dir():
        raise ValueError("Invalid import result directory")
    try:
        identifier = uuid.UUID(path.name)
    except ValueError:
        raise ValueError("Invalid import result directory")
    if AgentRun.objects.filter(id=identifier, goal__state="deleted").exists():
        raise ValueError("Invalid import result directory")
    return str(path)
