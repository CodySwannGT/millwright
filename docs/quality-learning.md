# When a quality rule can leave enforcement

Millwright measures the contribution of one rule at a time. The comparison asks which real defects would lose their last reliable check, which false alarms would disappear, and how much time the change might save. A protected rule stays in force. A missing observation never establishes that a rule is harmless.

A successful retirement moves the rule to **shadow**. Its analyzer still runs. A new finding stays available for independent review, and a confirmed lost detection restores enforcement. The machine can therefore remove an interruption while retaining the ability to discover a mistake.

## Run a review

1. Inspect `quality.packs` and `quality.prove`. Select the project's non-negotiable controls in its quality policy before collecting evidence. Keep independent checks and their protected cases outside the worker's write access.
2. Use `quality.scan` for history. Set aside representative, previously unseen revisions before selecting a remedy. Scan those revisions with `phase` set to `holdout` and `pins` set to the exact Git commit for each repository. A repeated source snapshot cannot become an independent case by changing the name, repeating the scan or switching phases.
3. Resolve findings against an independent source of truth. For example, run the affected journey with its dependency unavailable. Verify the promised persisted result and record the test reference. Check whether another **mandatory, retained** control independently rejects each defective case. An unrelated failure, a second optional rule or another copy of the same message cannot establish coverage.
4. Record outcomes with `quality.review`. Set `expected` to the current revision of that rule's quality case. The case starts at revision 1. Use the scan ID returned by `quality.scan`. Supply a reference to the independent evidence. Keep uncertain findings ungraded.
5. Run `quality.evaluate`. Inspect the reason, the historical and held-out measurements and the actual loss bound. By default a recommendation leaves enforcement unchanged. To accept an eligible retirement manually, submit `quality.retire` with the project, rule, exact proof and expected project revision. A changed policy, evaluator or evidence invalidates the earlier recommendation.
6. Keep reviewing new observations. Mark a newly confirmed defect in the shadow rule's review. Millwright restores the rule if the defect loses coverage. Use `quality.restore` with the current project revision for immediate manual recovery. Preserve the earlier outcome and correction.

For a reviewed case in which every finding proved harmless, an operator request can look like this.

```json
{
  "project": "appointments",
  "scan": "SCAN_ID",
  "rule": "py.silent-exception",
  "expected": 1,
  "reference": "Independent outage replay, booking persisted in both runs",
  "defects": [],
  "covered": []
}
```

An empty `defects` list is an affirmative label. Omit the review until the evidence supports it. For each true finding include one distinct defect ID. Use `covered` for the subset with independently demonstrated protection. First label the alternative check on the same case with the same defect IDs. Supply its rule ID in `covered_by` and include that rule among the project’s protected controls. For a lost booking with no other protection, use `"defects":["lost-booking"],"covered":[]`. Use `escapes` for confirmed regressions attributable to removal, including defects discovered outside a shadow scan. Include all applicable labels when correcting an earlier assessment.

## Read the project portfolio

Run `millwright guidance.audit '{"project":"appointments"}'` and inspect `quality.rules`. Each configured built-in or native rule has a current recommendation, reason, proof digest and measurement counts. The audit reads saved observations. It neither runs the quality analyzers nor supplies grades. It leaves project policy and enforcement unchanged. A project without selected packs has an empty portfolio.

| Observation | Meaning |
| --- | --- |
| `unobserved` | No usable cases under the current policy and evaluator. An unavailable evaluator leaves its proof unknown. |
| `never_fired` | The rule ran on the saved cases and produced no findings. |
| `ungraded` | At least one finding still needs a label. |
| `graded` | All observed findings have grades. Check the reason and holdout count before acting. |

`state` shows whether normal enforcement applies or a previously approved shadow decision is in effect. An active advisory rule retains its ordinary advisory behavior. `verdict` is the current result of `quality.evaluate`. A shadow row also shows the original `decision_proof` and the current `monitor_reason`. Pending labels still need review. The summary's eligible count includes active rules with evidence supporting retirement, even if automatic action is disabled.

## Authorize automatic shadowing

An owner may give standing permission for individual rules in project policy. The following example approves one rule. It leaves all other rules on their existing paths.

```json
{
  "quality": {
    "packs": ["python"],
    "protected": ["py.sql-value"],
    "auto_retire": ["py.silent-exception"],
    "trials": {"min_holdout": 4}
  }
}
```

When updating with `project.policy`, include all other intended policy settings and the current project revision. Omit the controller-managed `quality_retired` field. Unknown rules, wildcards, duplicates, protected rules and syntax checks are ineligible for the list. Omitting `auto_retire` or using an empty list leaves the decision manual.

After an owner grades an approved rule with `quality.review`, Millwright checks the same history, holdout, loss and benefit requirements used for manual retirement. It recomputes the proof against current evidence and verifies the recorded scan artifacts before applying the change in the grading transaction. An eligible review returns `retired` with `automatic` set to true, the original decision and the new project revision. A stale review or a missing report at activation fails the transaction. Keep the case ungraded until the independent review is complete. An empty defects list still asserts that the reviewed findings were harmless.

A subsequent confirmed loss or changed evidence can restore enforcement during review. Manual `quality.restore` and automatic rollback both pause automatic shadowing for that rule under the current policy revision. The portfolio shows `paused`. A fresh policy revision can renew or revoke permission. It also invalidates prior shadow decisions and starts a new evidence population. Other controls and worker permissions stay unchanged.

## Interpreting the evidence

The optional `quality.trials` settings express the project's evidence standard. Choose these before collecting the holdout.

| Setting | Meaning |
| --- | --- |
| `required_cases` | Protected case IDs or source content hashes that must be present. Source content hashes can be pinned before a policy-dependent case ID exists. |
| `min_holdout` | Minimum number of distinct, graded held-out snapshots where the rule fired. The structural minimum is one, with a separate graded historical example. |
| `min_review_seconds` | Minimum measured avoidable review time across held-out cases. Default zero. |
| `max_loss_upper` | Largest acceptable upper bound on the probability of losing a unique detection per held-out firing case. Omission leaves this extra statistical constraint disabled. |

Retirement needs no known lost detection across **all** supplied cases, complete labels for findings, the required cases, and evidence of a held-out benefit. A false positive removed, avoidable review time or consistently faster paired scans can demonstrate benefit. Unseen findings, ambiguous labels, duplicate source populations or missing required cases keep enforcement. An ungraded live finding is pending evidence and should be investigated.

The false discovery fraction divides false positives by graded findings. It does not estimate how many defects a rule missed. The one-sided 95% upper bound after zero observed losses in `n` independently sampled firing cases is `1 - 0.05 ** (1/n)`. For example, after ten such cases it remains about 26%. One case can prove a particular interruption unnecessary but says little about future workloads. Different source hashes alone cannot establish statistical independence. Keep related samples together, include rare high-impact cases and use fresh holdouts after tuning.

Pack wall time is shared by many rules. Adding per-rule pack totals double-counts compute. `review_seconds` is measured avoidable review effort for that rule. `without_seconds` requires a separately measured whole-scan comparison on the same revision and equivalent environment with only that rule removed. Leave unavailable timings absent. Shadowing alone does not imply a compute saving.

## Reproduce the decision checks

```sh
PYTHONPATH=tests python3 -B -m unittest -v test_quality_learning test_quality_portfolio
```

The tests execute the Python pack on three local fixture functions and independently check booking persistence during telemetry loss. Two harmless warnings support removal on the fixture population. The third loses a booking and triggers rollback. Additional cases use the actual whitespace scanner, Python syntax validation and exact string preservation. A separate controlled timing test checks arithmetic only.

The pure module returns a content-bound recommendation. The controller owns authentication, case custody, review references, policy activation and rollback. Hashes detect changes against protected records. They cannot establish the honesty of a grader or replace independent tests.
