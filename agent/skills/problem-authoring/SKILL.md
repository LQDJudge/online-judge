---
name: problem-authoring
description: Create or repair private LQDOJ programming problems end to end, including statements, editorials, generators, validators, solutions, judge tests and verification. Use for every problem creation or package edit.
---

# Problem authoring

Read `references/statement-format.md` and `references/editorial.md` before writing.
For new problems and test-data changes, read `references/testcase-planning.md`,
including its native manifest example and upload-error recovery instructions.
Keep time limit × real case count within the default 180-second total judging
budget. Use `check_judging_budget`; a justified higher budget requires explicit
human approval through its returned link before saving. Never self-approve.
Plan and review the generator and coverage first, execute and verify inputs/answers
in the sandbox, then configure a native LQDOJ C++ generator with per-case arguments.
Its stdout is input and stderr is the expected answer. Python scripts are allowed
for independent oracles and tooling; they do not replace the final native generator.
Measure generation including embedded answer computation against the problem time
limit. Materialize static tests as a fallback when native generation is too slow.
Read `references/generator.en.md`, `references/checker.en.md`,
`references/validator.en.md`, and `references/scoring.en.md` for judge requirements.
Vietnamese versions use the `.vi.md` suffix. `references/generator-template.md`
provides an optional starting point. Never copy the example task into a new problem.
For imported contest problems, also read
`../package-import/references/create-problem-notes.md`: it adapts the create-problem
workflow's official semantics, scoring, notation, visuals and statement review gate.

1. Read `get_context` for scope, limits, languages and existing drafts. Research with
   problem/semantic search and owned/public `read_site`; search is not originality proof.
2. Design the task, proof and complexity. Write a precise statement and editorial,
   independent reference and brute/oracle, deterministic generator and validator.
   Write files in `/workspace`; compile with g++ and run random differential,
   boundary, maximum-size and invalid-input tests. Record seeds and actual results.
3. Use level-four headings, nested question/Input/Output sample panels and collapsed
   explanations. Include every exact sample input/output pair among saved judge cases.
   Both spaced and unspaced headings work. Case points are relative weights and need
   not sum to 100. Document explicit subtasks or special scoring when applicable.
4. Upload using `save_problem` or `save_problem_files`. Memory limits are KiB.
   Set `organization_id` only when the prompt requests a member organization; use
   `list_organizations` to resolve it. Personal private drafts need no organization.
   Prefer `test_data_mode="generator"`, `generator_language="cpp"` and one
   nonempty `generator_args` line per test, including samples. Implement a sample
   mode in C++ that emits the exact sample input on stdout and answer on stderr;
   the mode applies to the whole suite, so omitting arguments cannot make a row
   static. Run that exact C++ generator offline first and
   upload its verified input/output pairs as well: they support sample checks and
   an audit archive, while the judge executes the configured generator. Check
   `get_test_data_config` for mode, arguments and full case count. If generation
   exceeds the problem time limit, use `test_data_mode="static"` with the same
   complete verified suite; report why the fallback was necessary.
   Testlib headers are not bundled in the sandbox; use standalone code or provide
   a required header. Checker protocol and scoring follow the reference docs.
5. Run `check_statement_format` and fix all issues. Submit every saved reference and
   plausible negative solution using `submit_solution`; run `validate_problem`.
   Use `execution_status` for real results. ALWAYS run `bash sleep 5` before polling
   a pending job again. Pending or stale results are not passes.
6. Run `review_statement` and wait for it to pass.
   Statement review is an independent host-run call to the selected review model.
7. Repair findings, re-upload and rerun every required check at the new revision.
   `rejudge` creates a fresh submission. Optional `review_problem` adds broader
   pipeline feedback. Judge availability does not prove package synchronization.
8. Call `mark_ready` only after all required checks pass at the current revision.
   Report concrete private draft links, results and remaining work. A human accepts
   and publishes; never claim publication or approval.

Package edits invalidate readiness. `/workspace` is disposable between runs;
recover prior artifacts with owned `read_site` and saved configuration APIs.

For a statement-only edit, use `update_problem_statement` after reading the
statement-format reference. This tool rejects malformed headings/sample panels
and preserves all saved test data, solutions, generators, validators, attachments
and editorial. Do not regenerate or re-upload the full package to change its
presentation. Re-read the saved statement, run `check_statement_format` and
`review_statement`, and report failed or missing checks honestly. A format pass
does not establish that the underlying problem or test data are correct.

## Contestant attachments

For generated plots or diagrams, read `references/diagrams.md`. Matplotlib is
installed with a headless backend; generate, inspect and verify the image before
uploading it as a contestant attachment.
Use `upload_image` for ordinary PageDown illustration URLs in statements/posts;
it can run before a problem exists. It has the PageDown image-size limit (normally
5 MiB) and no per-object access checks on the returned image URL. Use the attachment
flow below for other contestant files or permission-checked problem images.

After creating a private problem, use `upload_problem_attachment` for a generated
file in `/workspace`, or `thread_attachment_id` to copy an uploaded/downloaded
thread file. Supported files include diagrams, PDFs, starter code, headers and
contestant data archives. Upload only files intended for contestants: never expose
reference solutions, hidden tests, answer keys or the entire authoring package.
Workspace paths are limited to 100 MiB; thread files to 100 MiB. Each problem allows
10 attachments and 500 MiB total. Workspace files stream as binary in fixed-size chunks; contents stay out of model tool arguments.

Use the returned permission-checked URL for Markdown downloads or statement images.
`list_problem_attachments` reports URLs, filenames, sizes, checksums and previews of
small text files. `update_problem_attachment` changes the description/order or
renames a file while preserving its extension. Review the actual file before upload,
check its content and link afterwards, and resave statements if embedding a URL.
Every attachment edit invalidates readiness; rerun all required checks afterwards.
Independent statement review receives attachment metadata and small text previews;
it does not automatically inspect binary images, PDFs or ZIP contents. Describe and
verify those with the sandbox's image/file tools before claiming completion.
