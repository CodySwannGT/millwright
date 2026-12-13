# Reviewing guidance signals

`guidance.audit` identifies places to investigate in a pinned project snapshot. A finding is advisory. It grants no authority to change a control, edit an instruction, open a ticket or spend money.

| Code family | Evidence | What to check |
| --- | --- | --- |
| `import.*` | Standalone directives such as `@AGENTS.md`, `@./rules/checks.md` and `!include docs/guide.md` | Check the inventory and commit before calling a missing file stale. Inspect duplicate imports, cycles and references outside the snapshot against the real loader. |
| `skill.*` | Same simple frontmatter name in two SKILL.md files, with either identical or different normalized files | Verify simultaneous registration and precedence. Different clients can legitimately use the same name. |
| `instruction.*` | Repeated or opposing direct instructions in the same directory scope | Inspect the whole instruction, exceptions, inheritance and effective audience. |
| `ritual.*` | Unconditional delegation, recurring reviewer instructions or fixed action counts | Identify the original failure and who owns any requirement. |
| `harness.*` | Literal settings or adjacent invocations in agent, runner, hook or harness sources | Inspect reachable code and measured invocation counts. Similar calls may serve different independent roles. |

The scanner reads supplied text only. Paths and line numbers locate the evidence. Explanations use fixed text. Neither prompts nor command arguments are copied into the report. It follows local directives through the supplied map only. External references are never opened. Markdown examples inside fences and HTML comments are skipped. Source inspection uses narrow line shapes, without interpreting language syntax, resolving generated configuration or proving reachability. Unusual paths, multiline declarations and lines longer than 768 characters can escape detection. A clean report does not certify completeness.

The scanner bounds work at 20,000 inventory paths, 256 KiB per inspected file, 8 MiB inspected in total and 256 findings. `scan.limit` records exhaustion. The enclosing audit also reports its own inventory omissions and result truncation.

Preserve authorized scope, budgets, access, privacy, safety and independent checks. For a genuinely optional procedure, compare held-out work with and without it under equivalent conditions. Record quality, failure modes and cost per verified outcome. Keep inconclusive observations open. Do not use finding counts as deletion targets.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_guidance_patterns` for paired examples, disclosure checks and deep graph traversal.
