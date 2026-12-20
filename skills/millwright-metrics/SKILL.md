---
name: millwright-metrics
description: Diagnose a factory delay, retry, review, cost or outcome and decide whether to test a change using project-scoped Millwright tools.
---

Start with `improvement_next`. Read the objective, open investigations, limits and earlier trials. Resume useful work before starting a new comparison. Leave the baseline in place when the evidence or grant is insufficient.

1. Choose a consequential observation. Ask what improved for users, which failures took extra work to discover and which outcomes a faster process might hide. The signal order is a starting point. Check each series for truncation. Use `metrics_catalog` for units and `metrics_query` for the denominator, sample, missing values and groups. Restrict the comparison to similar work. Local project scope is fixed by the operator.
2. Follow a `ref` with `metrics_explain`. For CI, pass the string tags `repository`, `run_id` and `attempt` to `metrics_timeline`. Use `next_offset` to read further. Overlapping runner time, elapsed delay, idle worker time and charges answer different questions.
3. Check `metrics_score` with the agreed outcome basis and follow-up window in seconds. Include failed and unfinished work. Use `metrics_reconcile` for a known provider and period. Report missing receipts explicitly. A skipped review, an archive and a production deployment have different meanings.
4. Use `metrics_compare` on matched windows to test the explanation. A difference alone cannot establish a cause. Identify alternative explanations and what evidence would change the decision.
5. If a protected trial is warranted, follow [the intervention protocol](../../docs/improvement.md). For a proposed check order, consider the discovery score on held-out failures. Preserve the cases, checks, resource limits, authorization and rollback conditions. Recheck on subsequent eligible work. Withdraw a preference if the gain disappears or protected outcomes worsen.

These tools only read observations. Never spend, run a workflow, expand access or change grading rules to produce evidence. Keep raw identifiers and receipt material in the authorized installation.
