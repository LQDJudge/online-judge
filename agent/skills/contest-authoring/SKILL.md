---
name: contest-authoring
description: Plan and create private LQDOJ contests from verified problem drafts. Use for contest creation, problem selection and contest edits.
---

# Contest authoring

Read `get_context` and discuss audience, duration, topics, format and difficulty
unless the goal supplies them. Call `list_drafts` with `kind="problem"` and
`ready=true` to discover candidates across the current user's threads and daily
goals. Follow `next_offset` until enough suitable candidates are found; optional
`query` matches codes/titles and `goal_id` restricts the source workspace.
Use only ready private problem drafts belonging to this user.
Choose a coherent progression with distinct tasks. Check the saved statements and
verification evidence with `read_site(kind="problem", key=code, draft_id=id,
part="statement")` and, when useful, `part="editorial"` or `part="metadata"`.
The list reports recorded readiness; `save_contest` rechecks each live package
fingerprint. Never include another user's draft or a published/unverified problem.
If an existing candidate needs repair, give its source workspace link so the human
can continue authoring there; reading it here does not authorize editing it here.
Create missing problems in this thread using the problem-authoring skill.

Call `save_contest` with a unique key, title, Markdown description, selected codes,
format and start/end ISO 8601 timestamps with timezone offsets. Pass codes in
the intended contest order. Selected problems stay in their source workspaces;
the contest draft belongs to the current thread. The contest stays
hidden and unrated. If the prompt requests an organization, resolve it with
`list_organizations` and pass its `organization_id`; only memberships are allowed. Report its link and selected problems. A human chooses whether
to accept and publish. Existing contest metadata can be inspected with `read_site`.
