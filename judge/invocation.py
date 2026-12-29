"""Web-side admission for the judge's single-file invocation protocol v1."""

from uuid import uuid4

from judge.judgeapi import judge_request

LANGUAGES = frozenset(
    "C C11 C23 CPP03 CPP11 CPP14 CPP17 CPP20 CPP23 PY3 JAVA JAVA8".split()
)
MAX_INPUT = 256 * 1024


def supports_run(problem):
    data = getattr(problem, "data_files", None)
    return not data or not any(
        (
            data.output_only,
            data.is_communication,
            data.use_ioi_signature,
            data.interactive_judge,
        )
    )


def run_packet(problem, profile, language, source, stdin):
    limit = problem.language_limits.filter(language=language).first() or problem
    cpu = max(0.05, min(3, limit.time_limit))
    return {
        "name": "editor-run",
        "action": "start",
        "request-id": uuid4().hex,
        "user-id": profile.pk,
        "problem-id": problem.code,
        "request": {
            "language": language.key,
            "source": source,
            "stdin": stdin,
            "limits": {
                "cpu_seconds": cpu,
                "wall_seconds": cpu * 3,
                "memory_kib": max(16384, min(262144, limit.memory_limit)),
                "output_bytes": 65536,
            },
        },
    }


def bridge(packet):
    reply = judge_request(packet)
    if reply.get("name") != "editor-run-result":
        raise ValueError("Editor runs unavailable on this bridge")
    return reply["result"]
