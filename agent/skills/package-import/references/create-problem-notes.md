Adapted from the statement review gate in `.claude/commands/create-problem.md`.

Use API tools only, keep imports private, and preserve full official semantics.
`save_problem` handles ProblemDataCompiler synchronization. Private points are
capped by site statistics; predicted tag difficulty remains review evidence.
Official tests take precedence over replacement generators. Checker variants
and argument order must match the source platform. Preserve source attribution;
never silently drop scoring groups, required callbacks or language restrictions.

## Statement Review Gate (required before local judging and publication)

For an official-contest import, review the Vietnamese LQDOJ Markdown statement against the official statement and scoring document before creating the final local package. This is a release gate, not a cosmetic pass.

- Include every subtask's score and its **complete, self-contained condition**. Never replace a constraint with wording such as "cấu trúc đặc biệt", "theo đề chính thức", or "special structure". Preserve formulas, index ranges, and query restrictions exactly.
- Verify mathematical notation after PDF/text extraction: fractions, modulo divisors, inequalities, subscripts, and multi-line formulas are frequent corruption points.
- State all language restrictions, required entry points, signature/communication callbacks, interaction rules, file-I/O requirements, and output-only constraints in the problem statement.
- Keep canonical LQDOJ headings: `#### Dữ liệu vào`, `#### Dữ liệu ra`, `#### Ràng buộc`, `#### Phân nhóm`, `#### Ví dụ`, `#### Nguồn`. Follow `joi26yo1homecoming2` for ordinary JOI statements, `joi26c1multi` for JOI communication/API statements, and `ioi25worldmap` for IOI signature/API structure, while keeping all section labels Vietnamese. Render ordinary input/output samples as Markdown/admonition blocks rather than raw pasted formatting; direct transcript fences are acceptable for communication examples.
- Write ordinary subtask definitions as simple Markdown list items, one complete condition per item. Use a table only for an inherently tabular or piecewise scoring formula.
- Render and inspect both statements and editorials. In either `<ol>` or `<ul>`, display LaTeX must be surrounded by blank lines and indented four spaces as a nested block; reject one-to-three-space-indented `$$` delimiters and confirm that subsequent prose stays in the same `<li>`.
- Audit semantic visuals page by page against the official PDF/source package. Measure crops on native-resolution renders and inspect each final image at native resolution; reject clipped labels/borders/arrows and neighboring prose/captions. Scaled previews and `pdfimages` searches alone do not clear a statement.
- Compare every sample input/output with the official package and ensure the imported tests reproduce the official scoring groups.
- Run a targeted placeholder scan over the generated statement and importer before publish: `theo đề chính thức`, `cấu trúc đặc biệt`, `ràng buộc đặc biệt`, `special structure`, `special tree`. Any match requires an explicit review decision.

