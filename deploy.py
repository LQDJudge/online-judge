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
        read(
            "python",
            # Each poll starts Django in a fresh process. Keep other warnings visible.
            "-W",
            "ignore:Accessing the database during app initialization is discouraged"
            ":RuntimeWarning:django.db.backends.utils",
            "manage.py",
            "bridge_status",
            "--json",
            "--detail",
            timeout=25,
        )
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
        active = data["active-submissions"]
        queued = data["queued-submissions"]
        validating = data["active-validations"]
        pending = data["queued-validations"]
        if not (active or queued or validating or pending):
            return True
        print(
            f"Bridge busy. Submissions {active} active, {queued} queued. "
            f"Validations {validating} active, {pending} queued.",
            flush=True,
        )
        return False
    # Submissions requeue on disconnect. Avoid interrupting validations.
    worker = next(j for j in data["judges-detail"] if j["name"] == name)
    return worker["current-validation"] is None


def inspect(container, field):
    return read("docker container inspect -f", "{{." + field + "}}", container)


def image_tags():
    rows = read(
        "docker image ls --no-trunc --format", "{{.Repository}}:{{.Tag}} {{.ID}}"
    )
    return dict(row.split() for row in rows.splitlines())


def inventory():
    # A failed Docker command must never look like an empty host.
    rows = read("docker ps -a --format", "{{.Names}} {{.State}}")
    containers = dict(row.split() for row in rows.splitlines())
    return containers, image_tags()


def promote(repo, image, tags):
    latest, previous = f"{repo}:latest", f"{repo}:previous"
    current = tags.get(latest)
    if current and current != read("docker image inspect -f", "{{.Id}}", image):
        # Keep even a single-tag rollback addressable until the whole deploy succeeds.
        retiring = tags.get(previous)
        if retiring and retiring != current:
            suffix = retiring.removeprefix("sha256:")[:12]
            run("docker tag", retiring, f"{repo}:previous-{suffix}")
        run("docker tag", current, previous)
    run("docker tag", image, latest)


def old_releases(tags, in_use):
    for repo in ("bridge", JUDGE_IMAGE):
        current = tags.get(f"{repo}:latest")
        previous = tags.get(f"{repo}:previous")
        # Never guess a rollback from image creation dates on an existing host.
        if not current or not previous or current == previous:
            continue
        for ref, image in tags.items():
            name, _, tag = ref.rpartition(":")
            if name != repo or image in (current, previous) or image in in_use:
                continue
            if re.fullmatch(r"(release|previous)-([0-9a-f]{8}|[0-9a-f]{12})", tag):
                yield ref


def cleanup_docker():
    # Include stopped containers. Never force removal or prune unrelated images.
    ids = read("docker ps -aq --no-trunc").splitlines()
    in_use = set()
    if ids:
        rows = read("docker container inspect -f", "{{.Image}}", *ids)
        in_use.update(rows.splitlines())
    for ref in old_releases(image_tags(), in_use):
        run("docker image rm --no-prune", ref)
    run("docker builder prune --all --force --filter", "until=168h")


def grading_plan(state, steps, containers, tags, judge_range):
    observed = {n for n in containers if re.fullmatch(r"judge[0-9]+", n)}
    desired = set(state.get("judge_names", [])) | observed
    if judge_range:
        first, last = judge_range
        desired.update(f"judge{i}" for i in range(first, last + 1))
    names = sorted(desired, key=lambda n: int(n[5:]))
    for name in ["bridge", *names]:
        prior = containers.get(name)
        require(
            prior in (None, "created", "exited", "running"),
            f"{name} is {prior}. Resolve its state before deploying.",
        )
        if prior != "running":
            print(f"{'Start' if prior else 'Create'}: {name}")
            steps.add("start-bridge" if name == "bridge" else "start-judges")
    if "bridge" in steps or "bridge:latest" not in tags:
        steps.add("bridge-image")
    if "judges" in steps or (names and f"{JUDGE_IMAGE}:latest" not in tags):
        steps.add("judge-image")
    return names


def register_judges(first, last):
    """Only called for an explicit range, inside the site's Django shell."""
    import yaml
    from django.db import transaction
    from judge.models import Judge

    try:
        config = yaml.safe_load((HOME / "problems/__conf__/general.yml").read_text())
    except yaml.YAMLError:
        raise RuntimeError("Invalid general.yml") from None
    key = config.get("key") if isinstance(config, dict) else None
    require(
        isinstance(key, str) and 0 < len(key) <= 100, "Invalid judge key in general.yml"
    )
    with transaction.atomic():
        for i in range(first, last + 1):
            name = f"judge{i}"
            judge, _ = Judge.objects.get_or_create(
                name=name, defaults={"auth_key": key}
            )
            require(
                not judge.is_blocked and judge.auth_key == key,
                f"{name} is blocked or uses a different key. Registration unchanged.",
            )


def replace(name, expected, policy, *spec, prior="running", update=True):
    """Start missing services. Keep any old container until its successor is healthy."""

    def ready():
        try:
            return expected <= connected(status())
        except subprocess.CalledProcessError:
            if name != "bridge":
                raise
            return False

    active = prior == "running"
    old = inspect(name, "Id") if prior else None
    if not active and name == "bridge":
        listeners = read("ss -H -lnt")
        require(
            not any(
                row.split()[3].endswith((":9998", ":9999"))
                for row in listeners.splitlines()
            ),
            "Bridge ports already in use",
        )
    if not active and name != "bridge":
        require(
            all(j["name"] != name for j in status()["judges-detail"]),
            f"{name} is already connected from another container or host",
        )
    if old and not active and not update:
        run("docker start", old)
        try:
            wait_for(f"{name} to report ready", ready)
            require(inspect(old, "State.Status") == "running", f"{name} exited")
        except BaseException:
            run("docker stop -t 25", old)
            raise
        return

    print(f"Launching {name}", flush=True)
    new = read("docker create --network=host", *spec)
    try:
        if active:
            wait_for(
                f"{name} to be safe to stop",
                lambda: can_stop(name, expected),
                timeout=600 if name == "bridge" else 180,
            )
            run("docker stop -t 25", old)
            if name != "bridge":
                # Don't count an old heartbeat as proof that the new worker is ready.
                def offline():
                    return all(j["name"] != name for j in status()["judges-detail"])

                wait_for(f"{name} disconnect", offline, 30)
        if old:
            run("docker rename", old, f"{name}-previous-{old[:12]}")
        run("docker rename", new, name)
        run("docker start", new)
        wait_for(f"{name} and its peers to report ready", ready)
        require(inspect(new, "State.Status") == "running", f"{name} exited")
        run("docker update", f"--restart={policy}", new)
    except BaseException:
        print(f"Launch failed for {name}, stopping deployment", file=sys.stderr)
        run("docker rm -f", new)
        if old and inspect(old, "Name") != "/" + name:
            run("docker rename", old, name)
        if active and inspect(old, "State.Status") != "running":
            run("docker start", old)
            wait_for(f"{name} recovery", ready)
        raise
    if old:
        run("docker rm", old)


def build_judges(revision):
    image = f"{JUDGE_IMAGE}:release-{revision[:12]}"
    context = JUDGES / ".docker/tierlqdoj"
    run("docker build --build-arg", f"TAG={revision}", "-t", image, context)
    return image


def roll_judges(image, names, containers, rolling, save):
    mount = f"{HOME}/problems:/problems:rshared"
    command = [
        "run",
        "-c",
        "/problems/__conf__/general.yml",
        "--no-watchdog",
        "0.0.0.0",
    ]
    running = {n for n in names if containers.get(n) == "running"}
    # Restore capacity before replacing any currently serving judge.
    for name in sorted(names, key=lambda n: n in running):
        update = rolling is not None and name not in rolling["completed"]
        if name in running and not update:
            continue
        if name in running:
            require(len(running) >= 2, "Cannot roll the only running judge")
        replace(
            name,
            running | {name},
            "always",
            "--cap-add=SYS_PTRACE",
            "-v",
            mount,
            image,
            *command,
            name,
            prior=containers.get(name),
            update=update,
        )
        running.add(name)
        if update:
            rolling["completed"].append(name)
            save()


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


def switch_bridge(image, expected, prior, update):
    (HOME / "tmp_docker").mkdir(exist_ok=True)
    mounts = []
    for src, dst in [
        (HOME / "tmp_docker", "/tmp"),
        ("/run/mysqld", "/run/mysqld"),
        ("/run/memcached", "/run/memcached"),
        (SITE / "dmoj/local_settings.py", "/app/dmoj/local_settings.py,readonly"),
    ]:
        mounts.extend(["--mount", f"type=bind,src={src},dst={dst}"])
    replace(
        "bridge",
        expected,
        "unless-stopped",
        "--memory=700m",
        *mounts,
        image,
        prior=prior,
        update=update,
    )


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
    parser.add_argument(
        "--judge-range",
        nargs=2,
        type=int,
        metavar=("FIRST", "LAST"),
        help="register and remember an inclusive range, e.g. 1 10",
    )
    args = parser.parse_args()
    if args.judge_range and not 1 <= args.judge_range[0] <= args.judge_range[1]:
        parser.error("judge range requires 1 <= FIRST <= LAST")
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
    web_steps = steps - {"celery", "bridge", "judges"}
    containers, tags = inventory()
    names = grading_plan(state, steps, containers, tags, args.judge_range)
    changed_names = names != state.get("judge_names")
    if args.judge_range:
        steps.add("register")
    else:
        state["judge_names"] = names
    updates = [
        (repo, target)
        for repo, old, target in [(SITE, head, site), (JUDGES, judge_head, judges)]
        if old != target
    ]
    if not steps and not updates:
        print("Already up to date.")
        if not args.dry_run and changed_names:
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
        "register",
        "bridge-image",
        "bridge",
        "start-bridge",
        "judge-image",
        "start-judges",
        "judges",
    )
    print("Plan:", ", ".join(s for s in order if s in steps) or "fast-forward only")
    print(
        "After success: clean old deployment images and unused build cache over 7 days old"
    )
    if "web" in steps:
        check_site()
    running = {n for n in names if containers.get(n) == "running"}
    if "judges" in steps:
        require(names, "Specify --judge-range FIRST LAST for initial provisioning")
        if args.judges or state.get("rolling", {}).get("target") != judges:
            state["rolling"] = {"target": judges, "completed": []}
        completed = state["rolling"]["completed"]
        print("Rolling:", ", ".join(n for n in names if n not in completed))
    if steps & {"judges", "bridge", "start-judges"} and "start-bridge" not in steps:
        require(running <= connected(status()), "A running judge is not ready")
    if steps & {"start-judges", "judges", "register"}:
        require(
            (HOME / "problems/__conf__/general.yml").is_file(),
            "Missing judge configuration",
        )
    if args.dry_run:
        return

    if "celery" in steps:
        run("sudo supervisorctl status celery celery-beat")
    bridge_image = build_bridge(site) if "bridge-image" in steps else "bridge:latest"
    save()
    for repo, target in updates:
        run("git merge --ff-only", target, cwd=repo)
    if web_steps:
        deploy_web(web_steps)
        state["web"] = site
        save()
    if "celery" in steps:
        run("sudo supervisorctl restart celery celery-beat")
        state["celery"] = site
        save()
    if args.judge_range:
        first, last = args.judge_range
        run(
            "python manage.py shell -c",
            f"from deploy import register_judges; register_judges({first}, {last})",
        )
        # Remember new names only after the database transaction succeeds.
        state["judge_names"] = names
        save()
    if steps & {"bridge", "start-bridge"}:
        switch_bridge(
            bridge_image, running, containers.get("bridge"), "bridge" in steps
        )
    if "bridge-image" in steps:
        promote("bridge", bridge_image, tags)
        state["bridge"] = site
        save()
    judge_image = (
        build_judges(judges) if "judge-image" in steps else f"{JUDGE_IMAGE}:latest"
    )
    if steps & {"judges", "start-judges"}:
        roll_judges(judge_image, names, containers, state.get("rolling"), save)
    if "judge-image" in steps:
        promote(JUDGE_IMAGE, judge_image, tags)
        state["judges"] = judges
        state.pop("rolling", None)
        save()
    try:
        cleanup_docker()
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"Warning: Docker cleanup incomplete: {error}", file=sys.stderr)
    print("Deployment complete.")


if __name__ == "__main__":
    lock = os.open(SITE, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main()
    finally:
        os.close(lock)
