# Which checks would stop a bad change?

After [adoption or refresh](quality.md), compare the project's declarations with the checks that the controller can verify. Choose a project you own.

```sh
millwright quality guardrails --project portal
millwright mission status --project portal --guardrails
```

The first command returns a project report. The second adds that same report to readiness. In a project-scoped MCP session call `quality_guardrails` without arguments. The report is advisory. Reading it does not execute project checks, send requests to providers, open tickets, change enforcement or authorize spending.

## Read the evidence

Check `index` and `pins` first. A mirror change, a prior parser or an unavailable index prevents current credit. A missing repository gives partial evidence. Refresh the project through its normal authorized process. Local edits outside the mirror are outside this comparison.

| Property state | What the evidence supports |
| --- | --- |
| `present` | At least one applicable blocking check has a matched positive and negative control. Read its scope before relying on it. |
| `weak` | There are declarations or configured checks, but the evidence falls short. A zero coverage floor or a surviving planted fault also gives this result. |
| `absent` | No recognized source in the indexed material, with no recorded gap in that scan. This describes the local search only. |
| `unknown` | The evidence is incomplete or the control may exist elsewhere. An empty repository cannot resolve external reviews, monitoring or recovery practices. |

For example, a workflow running a test command is a lead. The project may allow it to fail. The controller can credit a [required case](test-effectiveness.md) only against its own current baseline with a passing example and a detected fault. A cached run, a missing log, a stale verifier or an inconclusive mutant earns no such credit. A test that calls the right function but checks a constant can pass the ordinary example and miss the fault.

Use `properties` to inspect sources, stages, exceptions, thresholds and attached controls by property. A single tool can guard several properties. Unclassified commands stay under `custom`. Repository names, revision pins, file and path digests, line numbers when known, and report IDs support review without reproducing commands or matched text. Use the [inventory](quality.md) to locate a declaration. Up to six examples are shown per property alongside counts. Counts describe observations and may overlap. They do not count independent protections.

The scan recognizes common literal declarations. It cannot resolve every script, delegated workflow, runtime substitution, branch rule or external service. A configured quality pack proves specific rules only on its registered inputs. A new-finding rule permits some inherited findings. One verified rule does not imply complete coverage of a language, repository or customer journey. A negative Jest threshold is a count of permitted uncovered items. It is not interchangeable with a percentage.

`changes` compares the last distinct indexed revisions using the same parser. A declaration can disappear from view because it moved or became opaque. Inspect the evidence before concluding that enforcement changed. The floor comparison requires a single comparable nonnegative setting on each side. Reindexing the same revision preserves the comparison.

## Choose the next experiment

Check `history` for the latest 24 records of each kind, ordered by last write. Updating an old incident can bring it back into the sample. This order cannot define a chronological holdout. It lists incident and withdrawal leads separately. For an attributed escape, verify the incident, the first recorded escape, the completed periodic trace and its original snapshot, the adjacent release manifests, pins and both run logs. A passing predecessor and a failing release narrow the interval. Several commits or repositories can still be responsible. An absent or inconsistent input leaves attribution unconfirmed.

Each material proposal has an unapproved ticket draft. Review the incident already opened by periodic checks before filing work. Prefer the earliest reliable check for the outcome at risk. Active attributed escapes, weak controls and mission or path signals affect the order. A payment path can justify an earlier check than an internal sample. A path name is a reason to investigate. It grants no authority. Unknown costs remain null until measured.

Replay the same proposed check on affected source, its correction and independent clean changes. Keep setup errors separate. Count distinct failures, erroneous blocks and review time. Separate retrospective examples from later cases that were unavailable during design. Measure the tradeoff again on those later cases before changing placement.

For configured rules, read the observation and graded outcomes under each control. Unobserved or ungraded findings cannot demonstrate a low false-positive rate. Pack time is shared across rules and must not be added once per rule. Use [rule evaluation](quality-learning.md) for independent review, held-out results and reversible retirement. The report grants no exemption and makes no placement or retirement decision.
