# LQDOJ agent

Superuser workspaces for problem, contest and post authoring, daily goals, and
problem-package conversion. Django owns authentication, permissions, site tools,
run admission and durable records. Pi runs inside a restricted Docker sandbox;
model requests go through the trusted gateway to Poe.

## Runtime

- Each superuser owns their threads, goals, uploads and drafts. Other users cannot
  access the agent routes; another superuser cannot access someone else's workspace.
- One shared Docker cache runs up to five active agents. Each thread has a unique
  Unix UID, private directory and session. Chat Pi processes remain warm for up to
  ten idle minutes; at most two idle processes remain. Daily goals start fresh model
  context while keeping workspace files.
- The sandbox has no external network, host application mounts, production keys or
  Docker socket. It has a read-only root, 5 GiB memory, 5 CPUs and 384 PIDs.
- Thread limits include 64 processes, 256 open files per process, 128 MiB per file,
  768 MiB aggregate RSS, a sustained CPU guard, and a 1 GiB / 50,000-entry workspace.
  Memory and CPU guards sample usage; Docker provides the hard container ceiling.
- Files, session state and thread temporary files live under `/workspaces/t<ID>`.
  Completed runs checkpoint to S3 before releasing their workspace lease. Failed
  uploads leave a dirty marker; the control worker retries and blocks rotation.
- The shared container rotates after one day when idle and fully checkpointed.
  A missing thread cache restores from S3. Retain the site's `SECRET_KEY`: it derives
  workspace object paths, so changing it requires a backup-key migration.
- Uploaded files support 100 MiB and expire after three days. Workspace checkpoints
  have a separate lifecycle; do not apply the upload expiry rule to workspace objects.

## Code map

| Component | Files |
| --- | --- |
| Chat, schedules, drafts, uploads, settings | `views.py`, `forms.py`, `models.py` |
| Admission, daily dispatch, cleanup and recovery | `scheduling.py`, `tasks.py` |
| Docker cache and Pi run lifecycle | `sandbox.py`, `runtime.py`, `docker/manager.mjs` |
| Authorized Poe requests and site tools | `gateway.py`, `tools.py`, `docker/tools.ts` |
| Authoring guidance | `skills/` |
| Durable workspace checkpoints | `workspace_storage.py`, `docker/snapshot.py` |
| Private realtime events and replay | `realtime.py`, `../resources/agent*.js` |
| Package conversion and human field Apply | `importing.py`, `../judge/views/package_import.py` |

Skills contain workflow instructions; tools expose authorized site operations.
Drafts are private site objects. Accepting a draft records a human selection; it
does not publish the object. Contest assembly can use any draft owned by the
current user, including drafts from other threads.

## Package import

The existing problem Import tab keeps its upload, preview, field mapping and Apply
UI. ZIP conversion uses an owned agent thread and the dedicated agent queue.
Only active superusers can run conversion. Its tools cannot mutate the target
problem; human Apply remains responsible for saved fields. The synchronous Kaggle
CSV bootstrap is retained. Import outputs are scoped to the owner, target problem
and run under `AGENT_STATE_ROOT/imports`.

Conversion instructions are in
`skills/package-import/references/field-import.md`. IOI-style packages preserve
subtasks and min scoring when the judge format supports them. Unsupported signature
graders or dependencies must be reported for human review.

With `AGENT_ENABLED=False`, new agent runs and ZIP AI conversion are disabled.
Ordinary problem editing and synchronous Kaggle bootstrap remain available. The
old magazine-generation command and task have been removed; update any external
cron entries before deploying.

## Development checks

From the repository root:

```bash
source ../dmojsite/bin/activate
python3 manage.py test agent judge.tests.test_blog_composer judge.tests.test_problem_data_forms
python3 manage.py makemigrations --check --dry-run
python3 manage.py check
npm --prefix websocket ci
npm --prefix websocket test
npm --prefix agent/docker ci --ignore-scripts
node --test agent/docker/resource-limits.test.mjs agent/docker/test-session-restore.mjs
```

Live model/judge tests require isolated local storage, the dedicated workers,
Celery Beat, the WebSocket daemon and a test judge. Use `agent.e2e_settings` for all
test processes; never use it as production settings. `manage.py agent_e2e` creates
private fixtures and uses the configured Poe key. Synthetic runtime stress tests
can verify isolation and capacity without sending prompts to external models.
Run `DJANGO_SETTINGS_MODULE=agent.e2e_settings python3 manage.py agent_runtime_smoke`
for the five-slot Docker/Pi rehearsal. It uses a separate container/state root,
synthetic completions and disposable database goals; it does not call Poe.

## Production

Follow [the deployment guide](../.docker/agent/README.md). Keep the feature disabled
until the sandbox image, production configuration, restore behavior and five-slot
capacity have passed on the intended worker host. Production enablement is an
operator action; passing local tests does not verify the production environment.
Production Celery workers run under the site's existing Supervisor. Build only the
sandbox Docker image on deployment; a registry and containerized worker image are
optional. Add the dedicated `agent` and `agent-control` Supervisor programs alongside
the existing site worker and single Beat instance.
