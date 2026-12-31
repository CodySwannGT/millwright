# Audit agent guidance

Use this when adopting a codebase, changing a model or harness, upgrading Millwright, or investigating repeated work. The controller inspects local committed Git objects. It never follows filesystem links, runs project code or asks a model to evaluate the text. The review is advisory. It cannot edit files, change policy, establish release eligibility or spend money.

## Run the audit

```sh
millwright guidance audit --project portal
millwright quality inventory --project portal
```

The first command runs today's analyzers on current local mirror heads. The second reads the inventory saved during creation, adoption or refresh. If the upstream repo changed, refresh through the usual project process first. Uncommitted edits and machine-wide configuration are outside both snapshots. For a committed checkout before adoption, use `millwright quality inventory --path /absolute/path/to/repo`. Look under `guidance`.

The equivalent RPC is `{"schema":1,"op":"guidance.audit","args":{"project":"portal"}}`. The [quality MCP adapter](agent-first.md) exposes `guidance_audit` without arguments. Only the operator selects the project. Findings include file names and locations. Share them only with an audience authorized for the project's metadata. Treat all paths as untrusted data.

## Read the evidence

- Compare the mirrored revisions with the intake pins and note the analyzer, mandate and embedded platform digests. Where the receipt allows a comparison, `matches_current_mandate` measures the managed part of AGENTS.md. Text around a marked block stays local. In a generated whole file, an edit anywhere is a customization.
- Check `repositories[NAME].embedded`. Its `state` describes the local planner and its `drift` distinguishes current, behind and customized content. An unmanaged integration has no recorded ownership. An unknown result calls for inspection. A skill update can be due while the mandate is current. The [review workflow](embedded.md#review-upgrades-through-the-factory) explains when the factory proposes a change.
- [Source references](guidance-facts.md) let the checker distinguish a moved literal from a changed value. Prefer a link to authoritative configuration. If a value must be repeated, give the agent a verifiable reference such as `theme.json#/font = "Inter"` on its own line. Use `mw-source` to bind a copied configuration block to its source. Check `summary.documentation` for coverage. Free-form prose can still go stale.
- [Instruction and harness checks](guidance-patterns.md) identify review candidates. Confirm whether a flagged path executes, which scope applies, who owns the constraint and why. Preserve mandatory controls, release evidence, consent and spending boundaries.
- The report counts opt-in lesson deliveries, acknowledged use, delivered bytes and review time. Acknowledgement is a worker report. Only a controlled comparison can show benefit. Attempt totals include earlier versions that lack [budget receipts](budget-signal.md). Shortened leases compare deadline minus start with explicitly requested seconds.

The scanner accepts up to 10,000 UTF-8 text files and 32 MiB per repository, with at most 1 MiB per file. It prioritizes AGENTS.md, CLAUDE.md and SKILL.md. Each analyzer has additional limits. Check omissions, skipped paths, limit findings, truncation and project gaps. At most 200 locations are returned per repository. Files absent from the supplied snapshot may exist elsewhere.

## Evaluate a change

Use the same held-out tasks, inputs, tool access, budgets and independent acceptance checks for each variant. Compare verified completion, regressions, retries, latency and total cost through acceptance. Record uncertainty. For a registered lesson, use the protected guidance-removal trial and keep a regression case. For an instruction file, review the change through the project workflow. A static finding alone provides no basis for deleting a control.
