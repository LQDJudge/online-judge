# Agent deployment and rollback

Production uses the existing Supervisor-managed Django/Celery installation. Build
one new Docker image for the sandbox from the release checkout on its Docker host.
A registry and containerized Celery workers are optional. Start with
`AGENT_ENABLED=False`; enable only after the host checks below.

## Host and settings

Use a Linux Docker host for the agent workers; a separate worker host is optional.
The trusted agent workers need the Docker
socket, which grants host-level authority. Keep ordinary site workers off that
socket. The sandbox child never receives it. Use Docker's default seccomp profile,
cgroup memory/CPU/PID support and an unprivileged controller UID with access to the
socket group. Do not run Docker in privileged mode or expose the daemon over TCP.

Budget at least the configured 5 GiB sandbox ceiling plus 2 GiB authoring controller,
512 MiB control worker, Docker and OS overhead. A host with 12 GiB or more leaves
headroom for five runs; colocated web/judge/database services need additional memory.
Confirm the actual peak with the five-run rehearsal; these figures are a budget,
not a throughput guarantee. Monitor available disk: thread caches, imports and local
checkpoints also consume space. Individual workspace quotas do not cap all disk use.

Use the same repo, Python virtual environment and production settings as the
existing site worker. Install the Docker CLI for the dedicated agent workers and
ensure their Unix service account can access the Docker socket. Group permissions
apply to the entire Unix account, not to an individual Supervisor program.

Set `AGENT_STATE_ROOT` to one short, absolute directory shared by the web process,
agent worker and control worker (for example `/var/lib/lqdoj-agent`). Pre-create it
with mode `0700`, owned by their service account. If the web and workers run on
separate hosts, that controller state must be shared rather than independent local
directories. The same Unix account is the simplest setup for the private state files.
`DMOJ_PROBLEM_DATA_ROOT` must be writable and refer to the same shared filesystem or
object-storage backend as the judges. DB, broker, cache, S3 and judge endpoints must
be reachable from the worker host.

Set these in the site's normal production `local_settings.py` and use the same
settings/SECRET_KEY for the web, agent worker, control worker and Beat:

```python
AGENT_ENABLED = False
AGENT_STATE_ROOT = '/var/lib/lqdoj-agent'
AGENT_DOCKER_IMAGE = 'lqdoj-agent:1.2.8'  # Locally built sandbox image
AGENT_MAX_CONCURRENT_RUNS = 5
AGENT_QUEUE = 'agent'
AGENT_CONTROL_QUEUE = 'agent-control'
AGENT_WORKSPACE_STORAGE_ALIAS = ''
AGENT_WORKSPACE_STORAGE_PREFIX = 'agent-workspaces'
# Empty bucket setting uses the configured media bucket.
AGENT_WORKSPACE_S3_BUCKET = ''
AGENT_WEBSOCKET_ENABLED = True
EVENT_DAEMON_USE = True
# Use your internal daemon URL, external HTTPS URL, and shared daemon key.
```

Keep Poe/S3/broker credentials in the existing production settings or secret manager.
Do not bake them into the sandbox image. Workspace objects use opaque keys and
signed S3 URLs; verify the media bucket/CDN policy does not make this prefix publicly
readable. Preserve `SECRET_KEY`, since it derives the object paths. Keep snapshots
while a thread is retained; thread deletion removes its backups. Define any older
snapshot retention policy separately from the three-day upload cleanup.

## Build and checks

From the repository root, with the virtual environment active:

```bash
docker build -t lqdoj-agent:1.2.8 agent/docker
docker image inspect lqdoj-agent:1.2.8 --format '{{.Id}}'
```

No image publication is required. Build on the Docker host that runs the sandbox,
record the image ID and retain the previous image for rollback. For subsequent
releases, use a unique version or commit tag and update `AGENT_DOCKER_IMAGE`; avoid
reusing a tag because cache rotation compares the configured image name. Install
the release's Python requirements in the existing site virtual environment,
including django-storages, before restarting the Supervisor programs.

Run the site's normal CSS/static/translation build, back up the database, then apply
all migrations with the feature disabled. Check:

```bash
python3 manage.py makemigrations --check --dry-run
python3 manage.py migrate --plan
python3 manage.py migrate
python3 manage.py check --deploy
python3 manage.py agent_preflight --storage-probe
```

`agent_preflight` checks the configured host paths, image, Docker resource support,
migrations and optional storage round trip. Run it on the Docker host or inside the
trusted worker account. It does not enable the feature or call a model. Resolve production
HTTPS/cookie warnings with the site's existing deployment owner.

## Start and rehearsal

Add the two programs from `supervisor.conf.example` to your existing Supervisor
configuration, replacing the repo/virtualenv paths, service user and log directory.
The example uses the default `agent` and `agent-control` queue names; keep commands
in sync with settings if you rename them. Create the log directory with suitable
ownership before loading the config. `%%h` passes Celery's `%h` hostname expansion
through Supervisor's interpolation.

```bash
supervisorctl reread
supervisorctl update
supervisorctl status lqdoj-agent lqdoj-agent-control
```

Keep the existing site worker and one existing Celery Beat instance. The site worker
still handles titles, reviews, judging callbacks and other site tasks. Explicitly
restrict its queues so it does not consume `agent` or `agent-control`. The new agent
worker consumes only `agent` with concurrency five. The control worker consumes
only `agent-control` with concurrency one, keeping cancellation, checkpoint retries,
cleanup and rotation responsive during long authoring runs. Restart the existing
site worker and Beat as part of deploying the new code/settings; do not add another
Beat process. Supervisor manages these Celery processes; the agent code manages the
shared sandbox container's daily rotation.

On staging using the same image/configuration shape, verify:

- Superuser chat works; anonymous, ordinary and other-owner requests cannot access it.
- Five simultaneous Pi runs finish; the sixth queues and then runs. One cancellation
  or thread limit violation leaves peer runs working. Record peak RSS and disk use.

- Refresh/reconnect restores live chat events, rendered Markdown and LaTeX.
- A scheduled goal executes through Beat and resumes on the next scheduled day.
- Create and review a private problem, generate cases, submit/rejudge and read verdicts.
- Create a private contest from owned drafts and a private organization post.
- Import a public package, check subtask/min scoring, then apply selected fields.
- Upload/download an image and package, and verify retention cleanup.
- After checkpointing, recreate the cache and verify files, temporary files and context.
- Simulate a storage outage: dirty markers remain and rotation waits; restore storage
  and verify retry clears them. Delete a thread and verify backup deletion.

The reproducible synthetic capacity and restore check is:

```bash
DJANGO_SETTINGS_MODULE=agent.e2e_settings python3 manage.py agent_runtime_smoke --s3
```

Use isolated staging settings for this command. It creates disposable goals, uses
synthetic completions, cleans their checkpoints, and never calls Poe. This checks
the real Pi/container/S3 path; live model quality and Celery/WebSocket connectivity
still need the other checks in this list.

After passing, enable the flag in all processes and restart them consistently.
Start with manual superuser use; enable scheduled goals after observing normal runs.
Monitor failed/timed-out runs, oldest queued run, dirty markers, Docker OOM events,
host disk/memory, S3 failures and Poe errors/cost. Logs may contain private authoring
content; restrict their access. The Supervisor example bounds each worker log to
20 MiB with three backups.
Remove external cron jobs for the deleted `generate_magazine_posts` command.

## Upgrade and rollback

Disable the feature on web, site workers and Beat first to stop admission. Existing
runs can finish; keep the control worker alive to checkpoint. Inspect the run table
and dirty marker directory before stopping workers. The Supervisor example gives
authoring workers a 40-minute shutdown grace period. Never remove a cache volume while markers remain.

For an urgent stop, revoke/cancel running work through the operator tooling and stop
the controllers; preserve the cache and state root for recovery. Disabling the flag
alone does not instantly revoke an already running gateway capability.

Deploy or revert to the previous reviewed repo revision, compatible Python
requirements/settings, and retained sandbox image tag. Keep the agent tables and S3 objects; avoid reversing migrations during an
emergency rollback. When healthy, restart controllers, verify pending checkpoints,
then re-enable. ZIP AI import requires the enabled agent; ordinary editing and CSV
bootstrap remain available while it is disabled. Restoring the older ZIP importer
requires the prior release, since its old implementation was replaced.

## Optional containerized workers

`Dockerfile.worker`, `compose.yml` and `.env.example` provide an alternative for
hosting trusted Celery workers inside Docker. They are not needed for the production
Supervisor setup above. If you choose this alternative, build the site/worker images
from the same release, install the release requirements in the site image, and match
all host/container state and judge-data paths. Set the sample env values, then use:

```bash
docker compose --env-file /etc/lqdoj/agent.env -f .docker/agent/compose.yml build worker
docker compose --env-file /etc/lqdoj/agent.env -f .docker/agent/compose.yml config --quiet
docker compose --env-file /etc/lqdoj/agent.env -f .docker/agent/compose.yml up -d worker control
```

Use either Supervisor or Compose for these two workers, rather than starting both.
