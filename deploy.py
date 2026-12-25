#!/usr/bin/env python3
"""Deploy LQDOJ manually on the server as the site owner."""

import argparse
import fcntl
import functools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SITE = Path(__file__).resolve().parent
HOME = Path.home()
PYTHON = HOME / "dmojsite/bin/python"
JUDGES = HOME / "judge-server"
JUDGE_IMAGE = "vnoj/judge-tierlqdoj"
PIDFILE = Path("/tmp/dmoj-site.pid")


def run(command, *args, cwd=None, **kwargs):
    # Only split static command strings. Paths and other arguments stay separate.
    return subprocess.run(
        [*command.split(), *args], cwd=cwd or SITE, check=True, **kwargs
    )


def read(command, *args, **kwargs):
    return run(command, *args, stdout=subprocess.PIPE, **kwargs).stdout.decode().strip()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_for(description, check, timeout=180):
    print(f"Waiting for {description}...", flush=True)
    deadline = time.monotonic() + timeout
    while not check():
        require(time.monotonic() < deadline, f"Timed out waiting for {description}")
        time.sleep(2)


def status():
    data = json.loads(
        read("python", "manage.py", "bridge_status", "--json", "--detail", timeout=25)
    )
    require(data["name"] == "bridge-status", "Unexpected bridge response")
    return data


def connected(data):
    return {
        j["name"]
        for j in data["judges-detail"]
        if j["executor-count"] and j["problem-count"] and j["latency"] is not None
    }


def can_stop(name, expected):
    data = status()
    require(expected <= connected(data), "Judge capacity dropped, stopping rollout")
    if name == "bridge":
        return not any(
            data[key]
            for key in (
                "active-submissions",
                "queued-submissions",
                "active-validations",
                "queued-validations",
            )
        )
    # Submissions requeue on disconnect. Avoid interrupting validations.
    worker = next(j for j in data["judges-detail"] if j["name"] == name)
    return worker["current-validation"] is None


def inspect(container, field):
    return read("docker container inspect -f", "{{." + field + "}}", container)


def replace(name, expected, policy, *spec):
    """Keep the old container intact until its replacement is serving traffic."""

    def ready():
        try:
            return expected <= connected(status())
        except subprocess.CalledProcessError:
            if name != "bridge":
                raise
            # The bridge socket is unavailable while Django starts.
            return False

    print(f"Replacing {name}", flush=True)
    old = inspect(name, "Id")
    new = read("docker create --network=host", *spec)
    try:
        wait_for(f"{name} to be safe to stop", lambda: can_stop(name, expected))
        run("docker stop -t 25", old)
        if name != "bridge":
            # A stale heartbeat from the previous connection cannot pass readiness.
            def offline():
                return all(j["name"] != name for j in status()["judges-detail"])

            wait_for(f"{name} disconnect", offline, 30)
        run("docker start", new)
        wait_for(f"{name} and its peers to report ready", ready)
        require(inspect(new, "State.Status") == "running", f"{name} exited")
        run("docker rename", old, f"{name}-previous-{old[:12]}")
        run("docker rename", new, name)
        run("docker update", f"--restart={policy}", new)
    except BaseException:
        print(f"Restoring {name} and stopping this deployment", file=sys.stderr)
        run("docker rm -f", new)
        if inspect(old, "Name") != "/" + name:
            run("docker rename", old, name)
        if inspect(old, "State.Status") != "running":
            run("docker start", old)
            wait_for(f"{name} recovery", ready)
        raise
    # Retired judges with restart=always would rejoin on host reboot.
    run("docker rm", old)


def roll_judges(revision, names, completed, save):
    image = f"{JUDGE_IMAGE}:release-{revision[:12]}"
    context = JUDGES / ".docker/tierlqdoj"
    run("docker build --build-arg", f"TAG={revision}", "-t", image, context)
    mount = f"{HOME}/problems:/problems:rshared"
    command = [
        "run",
        "-c",
        "/problems/__conf__/general.yml",
        "--no-watchdog",
        "0.0.0.0",
    ]
    for name in names:
        if name in completed:
            continue
        replace(
            name,
            set(names),
            "always",
            "--cap-add=SYS_PTRACE",
            "-v",
            mount,
            image,
            *command,
            name,
        )
        completed.append(name)
        save()
    run("docker tag", image, f"{JUDGE_IMAGE}:latest")


def build_bridge(revision):
    image = f"bridge:release-{revision[:12]}"
    # Archive tracked release files only. Never send the host's home directory.
    dockerfile = "online-judge/.docker/bridge/Dockerfile"
    with tempfile.TemporaryFile() as archive:
        run(
            "git archive --prefix=online-judge/",
            revision,
            "--",
            ".",
            ":!dmoj/local_settings.py",
            ":!ai-model.json",
            stdout=archive,
        )
        archive.seek(0)
        run("docker build -f", dockerfile, "-t", image, "-", stdin=archive)
    return image


def switch_bridge(image, names):
    mounts = []
    for src, dst in [
        (HOME / "tmp_docker", "/tmp"),
        ("/run/mysqld", "/run/mysqld"),
        ("/run/memcached", "/run/memcached"),
        (SITE / "dmoj/local_settings.py", "/app/dmoj/local_settings.py,readonly"),
    ]:
        mounts.extend(["--mount", f"type=bind,src={src},dst={dst}"])
    replace("bridge", set(names), "unless-stopped", "--memory=700m", *mounts, image)
    run("docker tag", image, "bridge:latest")


def check_site():
    pid = int(PIDFILE.read_text())
    proc = Path("/proc") / str(pid)
    require(
        (proc / "cwd").resolve() == SITE
        and (proc / "comm").read_text().strip() == "uwsgi",
        "Wrong uWSGI master",
    )


# Shared imports need a restart in every process that loads them.
SHARED = (
    "judge/models/",
    "judge/contest_format/",
    "judge/judgeapi.py",
    "judge/event_poster",
    "judge/caching.py",
    "judge/auto_review/test_statistics.py",
    "judge/utils/problem_data.py",
    "judge/utils/problems.py",
    "judge/utils/submission_results.py",
    "judge/utils/unicode.py",
    "judge/tasks/submission.py",
    "judge/tasks/coordinator.py",
    "dmoj/settings",
    "dmoj_install_pymysql.py",
)
WORKERS = (
    "judge/ai_detector/",
    "judge/auto_review/",
    "judge/blog_composer/",
    "judge/chatbot/",
    "judge/ml/",
    "judge/moderation",
    "judge/package_import/",
    "judge/services/",
    "judge/utils/",
    "judge/markdown",
    "ai_features/",
    "llm_service/",
)


def affected(path):
    if (
        "/tests/" in path
        or path.startswith((".docker/dev-local/", "docs/", "sample_conf/"))
        or path.endswith(("/tests.py", ".md"))
        or path == "deploy.py"
    ):
        return set()
    if path == "requirements.txt":
        return {"dependencies", "migrate", "web", "celery", "bridge"}
    if "/migrations/" in path and path.endswith(".py"):
        return {"migrate", "web"}
    if path.startswith(
        (
            "judge/bridge/",
            "judge/management/commands/runbridged.py",
            "dmoj_bridge_async.py",
            ".docker/bridge/Dockerfile",
        )
    ):
        return {"bridge"}
    if path.startswith(SHARED):
        return {"web", "celery", "bridge"}
    if path.startswith(("judge/tasks/", "dmoj_celery.py")) or path.endswith(
        "/tasks.py"
    ):
        return {"celery"}
    if path.startswith(WORKERS) or path.endswith(("/models.py", "/apps.py")):
        return {"web", "celery"}
    if path.startswith("locale/") and path.endswith(".po"):
        steps = {"messages", "web"}
        if path.endswith("djangojs.po"):
            steps.update(("jsi18n", "static"))
        return steps
    if path.endswith((".scss", ".sass")) or path in (
        "make_style.sh",
        ".browserslistrc",
    ):
        return {"styles", "static"}
    if path.startswith("resources/") or "/static/" in path:
        return {"static"}
    if path.startswith("templates/") or path.endswith((".py", ".html")):
        return {"web"}
    return set()


def revisions(repo):
    require(
        read("git branch --show-current", cwd=repo) == "master",
        f"{repo} must be on master",
    )
    run("git diff --quiet HEAD --", cwd=repo)
    head = read("git rev-parse HEAD", cwd=repo)
    run("git fetch --quiet --no-tags origin master", cwd=repo)
    target = read("git rev-parse FETCH_HEAD", cwd=repo)
    run("git merge-base --is-ancestor", head, target, cwd=repo)
    print(f"{repo.name}: {head[:12]} -> {target[:12]}", flush=True)
    return head, target


def plan(state, site, judges, force):
    @functools.lru_cache(None)
    def changes(base):
        if base == site:
            return set()
        # Include both sides of renames, e.g. moving a task into a different package.
        paths = read("git diff --no-renames --name-only", base, site, "--")
        return set().union(*(affected(p) for p in paths.splitlines()))

    steps = changes(state["web"]) - {"bridge", "celery"}
    for service in ("bridge", "celery"):
        if service in changes(state[service]):
            steps.add(service)
    if state["judges"] != judges or state.get("rolling"):
        steps.add("judges")
    return steps | force


def deploy_web(steps):
    if "dependencies" in steps:
        run("python -m pip install -r requirements.txt")
    run("python manage.py check")
    if "migrate" in steps:
        run("python manage.py migrate --noinput")
    if "messages" in steps:
        run("python manage.py compilemessages -l vi -l en")
    if "styles" in steps:
        run("bash -e make_style.sh")
    if "jsi18n" in steps:
        for language in ("vi", "en"):
            run("python manage.py compilejsi18n -l", language)
    if "static" in steps:
        run("python manage.py collectstatic --noinput")
    if "web" in steps:
        check_site()
        run("uwsgi --reload", PIDFILE)
        run(
            "curl --retry 5 --retry-all-errors --max-time 12 -fsS -o /dev/null https://lqdoj.edu.vn/"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    overrides = ("web", "celery", "bridge", "judges", "migrate")
    for name in overrides:
        parser.add_argument(
            "--" + name, action="store_true", help=f"force the {name} step as well"
        )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and show the plan without deploying",
    )
    args = parser.parse_args()
    force = {name for name in overrides if getattr(args, name)}
    require(PYTHON.is_file(), f"Missing site virtualenv at {PYTHON.parent}")
    os.environ["PATH"] = f"{PYTHON.parent}:{os.environ['PATH']}"
    head, site = revisions(SITE)
    judge_head, judges = revisions(JUDGES)

    marker = SITE / ".git/lqdoj-deployed.json"
    if marker.exists():
        state = json.loads(marker.read_text())
    else:
        # Bootstrap from the installed checkouts before either fast-forward.
        state = dict(web=head, celery=head, bridge=head, judges=judge_head)

    def save():
        tmp = marker.with_suffix(".tmp")
        tmp.write_text(json.dumps(state) + "\n")
        tmp.replace(marker)

    steps = plan(state, site, judges, force)
    updates = [
        (repo, target)
        for repo, old, target in [(SITE, head, site), (JUDGES, judge_head, judges)]
        if old != target
    ]
    if not steps and not updates:
        print("Already up to date.")
        if not args.dry_run and not marker.exists():
            save()
        return
    order = (
        "dependencies",
        "migrate",
        "messages",
        "styles",
        "jsi18n",
        "static",
        "web",
        "celery",
        "bridge",
        "judges",
    )
    print("Plan:", ", ".join(s for s in order if s in steps) or "fast-forward only")
    if "web" in steps:
        check_site()
    if steps & {"judges", "bridge"}:
        containers = read("docker ps -a --format", "{{.Names}}").splitlines()
        names = sorted(
            filter(re.compile(r"judge[0-9]+").fullmatch, containers),
            key=lambda n: int(n[5:]),
        )
        require(
            len(names) >= 2 and set(names) <= connected(status()),
            "Need at least two judges and all local judges healthy",
        )
        if "judges" in steps:
            if args.judges or state.get("rolling", {}).get("target") != judges:
                state["rolling"] = {"target": judges, "completed": []}
            completed = state["rolling"]["completed"]
            print("Rolling:", ", ".join(n for n in names if n not in completed))
    if args.dry_run:
        return

    if "celery" in steps:
        run("sudo supervisorctl status celery celery-beat")
    if "bridge" in steps:
        image = build_bridge(site)
    save()
    for repo, target in updates:
        run("git merge --ff-only", target, cwd=repo)
    if steps - {"celery", "bridge", "judges"}:
        deploy_web(steps)
        state["web"] = site
        save()
    if "celery" in steps:
        run("sudo supervisorctl restart celery celery-beat")
        state["celery"] = site
        save()
    if "bridge" in steps:
        switch_bridge(image, names)
        state["bridge"] = site
        save()
    if "judges" in steps:
        roll_judges(judges, names, completed, save)
        state["judges"] = judges
        del state["rolling"]
        save()
    print("Deployment complete.")


if __name__ == "__main__":
    lock = os.open(SITE, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main()
    finally:
        os.close(lock)
