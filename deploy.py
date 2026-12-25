#!/usr/bin/env python3
"""Deploy LQDOJ manually on the server as the site owner."""

import argparse
import fcntl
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


def run(command, *args, cwd=SITE, **kwargs):
    # Only split static command strings. Paths and other arguments stay separate.
    return subprocess.run([*command.split(), *args], cwd=cwd, check=True, **kwargs)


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


def roll_judges(revision, names):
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


def deploy_site(args, revision, names):
    if args.celery:
        run("sudo supervisorctl status celery celery-beat")
    if args.bridge:
        image = build_bridge(revision)

    # Keep the original diff if an interrupted deployment is retried after merge.
    marker = SITE / ".git/lqdoj-deploy-base"
    if not marker.exists():
        marker.write_text(read("git rev-parse HEAD"))
    changed = read("git diff --name-only", marker.read_text(), revision).splitlines()
    run("git merge --ff-only", revision)
    if "requirements.txt" in changed:
        run("python -m pip install -r requirements.txt")
    run("python manage.py check")
    run("python manage.py migrate", "--noinput" if args.migrate else "--check")
    run("python manage.py compilemessages -l vi")
    if any(p.startswith("resources/") or p.endswith("djangojs.po") for p in changed):
        run("bash -e make_style.sh")
        run("python manage.py compilejsi18n -l vi")
        run("python manage.py collectstatic --noinput")
    check_site()
    run("uwsgi --reload", PIDFILE)
    run(
        "curl --retry 5 --retry-all-errors --max-time 12 -fsS -o /dev/null https://lqdoj.edu.vn/"
    )
    if args.celery:
        run("sudo supervisorctl restart celery celery-beat")
    if args.bridge:
        switch_bridge(image, names)
    marker.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    def flag(name, help_text):
        parser.add_argument(name, action="store_true", help=help_text)

    flag("--bridge", "also rebuild and restart the bridge")
    flag("--celery", "also restart Celery and beat via sudo")
    flag("--migrate", "apply pending migrations instead of checking")
    flag("--judges", "only roll the local judges one at a time")
    flag("--dry-run", "inspect the target and services without deploying")
    args = parser.parse_args()
    if args.judges and (args.bridge or args.celery or args.migrate):
        parser.error("--judges is a separate rollout")

    require(PYTHON.is_file(), f"Missing site virtualenv at {PYTHON.parent}")
    os.environ["PATH"] = f"{PYTHON.parent}:{os.environ['PATH']}"
    repo = JUDGES if args.judges else SITE
    if not args.judges:
        check_site()
    require(
        read("git branch --show-current", cwd=repo) == "master",
        f"{repo} must be on master",
    )
    run("git diff --quiet HEAD --", cwd=repo)
    revision = read(
        "git ls-remote --exit-code origin refs/heads/master", cwd=repo
    ).split()[0]
    print(f"{repo.name} -> {revision}", flush=True)

    names = []
    if args.judges or args.bridge:
        containers = read("docker ps -a --format", "{{.Names}}").splitlines()
        names = sorted(
            filter(re.compile(r"judge[0-9]+").fullmatch, containers),
            key=lambda n: int(n[5:]),
        )
        require(
            len(names) >= 2 and set(names) <= connected(status()),
            "Need at least two judges and all local judges healthy",
        )
        print("Connected:", ", ".join(names), flush=True)
    if args.dry_run:
        print("Dry run only. No deployment performed.")
        return

    run("git fetch origin master", cwd=repo)
    run("git merge-base --is-ancestor HEAD", revision, cwd=repo)
    if args.judges:
        run("git merge --ff-only", revision, cwd=repo)
        roll_judges(revision, names)
    else:
        deploy_site(args, revision, names)
    print(f"Deployed {revision}")


if __name__ == "__main__":
    lock = os.open(SITE, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main()
    finally:
        os.close(lock)
