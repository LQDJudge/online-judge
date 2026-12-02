Create, compile and verify files inside `/workspace`. Prefer native LQDOJ C++
generation: save `test_data_mode="generator"`, `generator_language="cpp"`, and a
nonempty `generator_args` line for every case, including samples. The judge runs
the saved generator with those arguments; stdout is input and stderr is the answer.
`save_problem` itself never executes source. Verified offline input/output files
are still required for sample checks and the audit archive. Read
`/opt/agent/skills/problem-authoring/references/testcase-planning.md` for the
manifest and sample-mode workflow. If measured native generation exceeds the
problem time limit, upload the complete verified suite in `test_data_mode="static"`;
in that mode the saved generator is an authoring artifact and the judge uses files.

Testlib headers are not bundled into this sandbox: use an available standalone
checker or provide the required header. Read
`/opt/agent/skills/problem-authoring/references/checker.en.md` and `scoring.en.md`
for the authoritative checker protocol and scoring rules; quitp uses a ratio in [0,1].
