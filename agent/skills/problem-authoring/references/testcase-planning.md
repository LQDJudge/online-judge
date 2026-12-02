# Generator-first testcase planning and review

Use this workflow when creating a problem or changing its test data. A statement-only
formatting request must preserve all judge artifacts. For an imported archive, audit
the existing generator and tests first; regenerate only when evidence shows a gap.

## Plan before writing files

Record a concise coverage plan: case family, parameters/seed, constraint or subtask,
the bug it targets, and the source of its expected answer. Include every exact sample,
small exhaustive cases where feasible, deterministic random small cases, minimum and
maximum bounds, degeneracies, adversarial structures, overflow and rounding cases,
and maximum-size stress cases. Random tests alone are insufficient. Check unstated
assumptions such as connectivity, reachability, uniqueness, ordering and tie handling
against the statement before generating anything.

Plan within the site's total judging budget: **time limit × number of real test
cases <= 180 seconds** by default (read the current limit from `get_context`).
This applies equally to static cases and native generated rows, regardless of
measured reference speed. For example, 60 cases at 3 seconds use the full budget;
90 cases at 2 seconds also use 180 seconds. Prioritize coverage and consolidate
redundant cases; choose a justified per-case time limit after measuring references.
Call `check_judging_budget` before generating/uploading a large suite. If a larger
budget is reasonably necessary, explain the exact proposed time limit, case count,
total seconds and coverage reason, give the returned human `approval_url`, and stop
before saving until approval is recorded. Only the human page can grant an
exception. An agent-provided approval flag, an old AC or superuser ownership does
not authorize one. Recheck the budget when the case count/time limit changes.

Review the algorithm and proof, and build an independent small-instance oracle. A
second implementation of the same flawed algorithm is insufficient evidence. Plan
plausible wrong and slow solutions and which case families should reject them.

## Generate first; package last

For graph generators, verify edge counts, endpoint and weight bounds,
duplicate/self-loop rules, reachability requirements and the maximum number of
available edges. Fail impossible parameters promptly; rejection sampling must
have a bounded fallback, not an unbounded loop. A shuffled vertex chain does not
guarantee a directed path from vertex 1 to N. Include tiny adversarial examples
that test the algorithm's actual choice: shortest versus longest eligible segment,
overlapping paths, repeated vertices and signed costs when relevant. Verify these
with exhaustive enumeration on small graphs, not the proposed reference alone.
Sample eligible edges without replacement when possible. Count the exact domain
used for uniqueness: `(u,v)` gives at most N*(N-1) non-self directed edges;
`(u,v,w)` with weights 1..W gives N*(N-1)*W triples. Fail or cap M against that
domain before entering a random loop. For every subprocess, check return code and
complete output; empty outputs from two crashed programs are not a match. Use short
timeouts for tiny cases and bound the entire differential-test batch. The sandbox
Bash tool enforces a 60-second default and a 120-second maximum, including explicit
longer timeout requests. Split large generation jobs into batches.

### Native LQDOJ generators and the agent upload API

The site's native **Generator file** is C++: command-line arguments select a test,
stdout contains its input and stderr contains its expected answer. **Generator
Script** contains one argument line per real test row. Generation runs within the
problem time limit. Read `generator.en.md` for the full protocol, fast stderr I/O
and examples. An input-only Python generator is an offline authoring tool, not a
native LQDOJ judge generator.

Prefer a native C++ LQDOJ generator as the final authoring artifact. Configure it
with `save_problem` / `save_problem_files`, `test_data_mode="generator"`,
`generator_language="cpp"`, and `generator_args` on every case. The API saves the
Generator file, Generator Script and generated test rows. Execute the exact source
and argument lines offline first:

```bash
g++ -O2 -std=c++17 generator.cpp -o generator
timeout 10s ./generator 100 1000 42 > tests/001.in 2> tests/001.out
```

Check the exit status before using either file. Keep logs and error messages out of
the answer stream, validate every input, and independently verify every answer.
Upload those verified input/output files alongside each argument line for sample
checks and an audit archive. Native judge rows omit file paths so the generator
actually runs. Read back `get_test_data_config` and check mode, script, arguments
and full case count. Saving source in static mode adds zero generated tests.

#### Samples are native generator cases too

Implement a deterministic sample branch in the same C++ generator, for example
`./generator sample 1`. It emits that sample's exact input on stdout and verified
answer on stderr and exits successfully. Use `"generator_args": "sample 1"` on
the sample row. The sample branch must work using only the saved generator source;
the judge does not have your sandbox's sample files. Embedding the sample text in
this branch is appropriate; do not embed hidden large tests as source literals.

The arguments are a string of command-line arguments, without `./generator`, shell
redirections or commands. Every row needs a nonempty single line, at most 2000
UTF-8 bytes. Empty, absent or null arguments are invalid. The upload API chooses
generator/static mode for the **whole suite**; omitting arguments cannot make an
individual sample row static.

#### File manifest example

This illustrates a sample plus a seeded generated case. Adapt the names and
argument modes to your actual generator; these two rows are not a coverage plan.
All referenced files must already exist inside `/workspace` as UTF-8 text.

```json
{
  "code": "exampletask",
  "name": "Example task",
  "test_data_mode": "generator",
  "generator_language": "cpp",
  "time_limit": 2,
  "memory_limit": 262144,
  "statement_path": "statement.md",
  "editorial_path": "editorial.md",
  "generator_path": "generator.cpp",
  "validator_path": "validator.py",
  "validator_language": "python",
  "checker": "standard",
  "solutions": [
    {"name": "reference", "language": "CPP17", "expected": "AC", "source_path": "reference.cpp"},
    {"name": "wrong control", "language": "CPP17", "expected": "WA", "source_path": "wrong.cpp"}
  ],
  "cases": [
    {"input_path": "tests/sample1.in", "output_path": "tests/sample1.out", "points": 1, "generator_args": "sample 1"},
    {"input_path": "tests/random1.in", "output_path": "tests/random1.out", "points": 1, "generator_args": "random 100 1000 42"}
  ]
}
```

Save it as `/workspace/manifest.json`, then call
`save_problem_files({"manifest_path":"manifest.json"})`. Setting
`generator_language="cpp"` alone does not activate native generation: explicitly
set `test_data_mode="generator"` (the API defaults to static mode).

Before upload, execute **every exact manifest argument line** with the compiled
generator, including samples. Check successful exit and valid input/answer streams,
independently verify answers and confirm they match the corresponding uploaded
files. Re-run selected arguments to check determinism. Match each sample to the
statement's exact pair. A reference agreeing with hand-written sample files does
not prove that the generator reproduces those files.

#### Recover from upload errors

- Missing/empty `generator_args`: fix the indicated row and implement or repair
  its generator mode. Removing the field and retrying will fail again.
- Invalid or oversized text: inspect field types, empty required text and UTF-8
  byte sizes. Limits are 100 bytes for the problem name, 100000 bytes each for
  statement/editorial, 65536 bytes per source, 2 MiB per input/output file and
  20 MiB for all testcase text. A short Vietnamese name can use more bytes than
  characters. Do not truncate task requirements to fit a limit.
- Package path escapes workspace: put the manifest and its files in `/workspace`;
  `/tmp` and `/attachments` are not accepted by this upload tool. Copy a needed
  attachment into the workspace first.
- Statement-format error: read the reported format issues and repair that markup.
  A generator or path error is not a reason to replace the statement with a minimal
  version or delete constraints, explanations or examples.

Keep the complete intended package, change the diagnosed cause, verify it locally
and retry. If the same failure remains unexplained, report the exact error and
unfinished work rather than repeatedly guessing or claiming a successful save.

Python is suitable for independent small-instance oracles and test harnesses;
it must not silently become the final generator. Measure maximum-case native
runtime including its embedded solution against the problem time limit. If it is
too slow, materialize the complete suite and use `test_data_mode="static"` as the
fallback. Keep the C++ source and argument recipe, and report why static tests were
needed. AC on two samples proves nothing about full constraint coverage.

1. Write a deterministic generator with explicit seeds and family/size parameters.
   Document a complete regeneration recipe in its saved source comments. Review its
   distributions, structural guarantees, count headers, bounds and subtask membership.
   Use native C++ with input on stdout and expected answer on stderr. Keep an
   independent solution/oracle for checking its embedded answer computation.
2. Compile/run the generator in `/workspace`. Generate input files first. Run the
   validator on every file; also check declared counts against actual records and
   check for trailing data. Test that the validator rejects representative invalid
   inputs. Fix invalid data rather than weakening validation to accept it.
3. Check generated answers against separate bounded reference-solution processes.
   Check exit codes, timeouts and output grammar. Compare small cases with the independent oracle;
   investigate and minimize every mismatch. Use mathematical invariants or another
   independent method for large cases where brute force is impractical. Never guess
   an output or treat unfinished output as a valid answer.
4. Measure generation and solution time separately, including maximum-size cases.
   Use explicit timeouts and fail on timeout/error. If an imported generator embeds
   a solution (including native input-on-stdout/answer-on-stderr conventions), run it
   offline in the sandbox and validate both streams. Use static fallback if its
   embedded answer computation exceeds the problem time limit.
5. Run the wrong/slow controls and document the actual failures and their intended
   reasons. Review the coverage plan, generator, validator, oracle/reference sources
   and actual run evidence with `switch_model(phase="review")`. Address findings, then
   switch back to author. This critique shares conversation context and complements
   execution and host verification; it is not an independent readiness certificate.
6. Only after these checks, prepare a file manifest with complete matching `.in`/`.out`
   files and exact generator arguments. Verify filenames, pair counts, sizes,
   hashes, sample inclusion, scoring and subtask membership. Prefer `save_problem_files` for upload.
   Choose generator mode first; choose static mode only for the measured fallback.
   The API retains verified offline files in an archive in both modes.
   Read back saved case metadata and compare the count and maximum input size
   with the coverage plan. A generator source field never substitutes for these
   tests. If constraints reach N=2000 but every uploaded input has N<=4, report
   missing stress coverage and continue generation; do not call the suite complete.
7. Submit saved references and negative controls on the real judge, run input
   validation and wait for terminal results. Run independent statement review,
   inspect any broader `review_problem` findings, and obey all current-revision
   `mark_ready` requirements. Re-uploading data invalidates previous evidence.

Report actual seeds, case counts, oracle comparisons, validator/negative-control
results, timing limits and remaining coverage gaps. Do not claim tests are valid
from a generator inspection or a statement-format pass alone.
