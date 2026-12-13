# When a quality rule can leave enforcement

Millwright measures the contribution of one rule at a time. The comparison asks which real defects would lose their last reliable check, which false alarms would disappear, and how much time the change might save. A protected rule stays in force. A missing observation never establishes that a rule is harmless.

A successful retirement moves the rule to **shadow**. Its analyzer still runs. A new finding stays available for independent review, and a confirmed lost detection restores enforcement. The machine can therefore remove an interruption while retaining the ability to discover a mistake.

## Run a review

1. Inspect `quality.packs` and `quality.prove`. Select the project's non-negotiable controls in its quality policy before collecting evidence. Keep independent checks and their protected cases outside the worker's write access.
2. Use `quality.scan` for history. Set aside representative, previously unseen revisions before selecting a remedy. Scan those revisions with `phase` set to `holdout` and `pins` set to the exact Git commit for each repository. A repeated source snapshot cannot become an independent case by changing the name, repeating the scan or switching phases.
3. Resolve findings against an independent source of truth. For example, run the affected journey with its dependency unavailable. Verify the promised persisted result and record the test reference. Check whether another **mandatory, retained** control independently rejects each defective case. An unrelated failure, a second optional rule or another copy of the same message cannot establish coverage.
4. Record outcomes with `quality.review`. Set `expected` to the current revision of that rule's quality case. The case starts at revision 1. Use the scan ID returned by `quality.scan`. Supply a reference to the independent evidence. Keep uncertain findings ungraded.
5. Run `quality.evaluate`. Inspect the reason, the historical and held-out measurements and the actual loss bound. A recommendation alone changes no controls. To accept an eligible retirement, submit `quality.retire` with the project, rule, exact proof and expected project revision. A changed policy, evaluator or evidence invalidates the earlier recommendation.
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
PYTHONPATH=tests python3 -B -m unittest -v test_quality_learning
```

The tests execute the Python pack on three local fixture functions and independently check booking persistence during telemetry loss. Two harmless warnings support removal on the fixture population. The third loses a booking and triggers rollback. Additional cases use the actual whitespace scanner, Python syntax validation and exact string preservation. A separate controlled timing test checks arithmetic only.

The pure module returns a content-bound recommendation. The controller owns authentication, case custody, review references, policy activation and rollback. Hashes detect changes against protected records. They cannot establish the honesty of a grader or replace independent tests.
