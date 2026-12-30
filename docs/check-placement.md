# Measure proposed check timing

An agent can recommend which local checks should block, run on a limited cohort or wait for periodic verification. This is a shadow evaluation. The actual plan, independent checks, spending, permissions, deployments and [client policy](assurance.md) are unchanged.

## Commit to a prediction

An owner operating the controller can use `run` with `until` set to `commit`. Before starting verification, call `check.predict` with the resulting candidate ID. This returns the exact plan's scope digest, the checks, their live timing, allowed alternatives and blocking reasons. Review the change and return one prediction for every listed local check.

```json
{
  "schema": 1,
  "op": "check.predict",
  "args": {
    "candidate": "<candidate id>",
    "scope": "<preview digest>",
    "choices": {
      "content": {"mode":"blocking","risk":0.08,"uncertainty":0.05,"seconds":1.5},
      "load": {"mode":"periodic","risk":0.02,"uncertainty":0.1,"seconds":34}
    }
  }
}
```

- `mode` can be `blocking`, `post_deploy` or `periodic`. Only a check already permitted to wait can be deferred. A shorter delay is allowed if the new placement is supported. The controller preserves a disallowed recommendation for scoring and records the effective choice as blocking. Unknown impact always blocks. Remote checks and other mandatory controls remain outside this selection.
- `risk` is the probability from 0 to 1 that this check will fail. `uncertainty` is the agent's estimated absolute error in that probability, also from 0 to 1. A value of 0.1 means ten percentage points.
- `seconds` estimates the elapsed work of running that check, including its setup. Use a value between 0 and 86,400. This is a time cost. A delayed check can still consume the same resources.

Resume the existing attempt with its original fence. An identical submission returns its receipt. The prediction cannot be edited after sealing. The controller rejects late submissions, including previously verified source trees under new candidate IDs and known baseline pins. The first independent run is linked before any checks execute. Changing the proof inputs invalidates the comparison. A retry cannot replace the first observation.

An enrolled worker can use `predictable_checks` in its received context and supply just the `choices` object in a private JSON file with `scripts/worker.py return --prediction FILE` and its normal transport and lease arguments. The list uses this ticket's scope and includes generated document and environment checks when applicable. Skip the optional prediction for an empty list. The controller resolves the actual plan again at return and requires complete coverage. Keep this file outside the source copy. Reuse the same file for a retry. The optional `worker.return` field is `prediction`. It is bound to the submitted tree by the existing patch, worker and lease checks. Invalid suggestions cannot authorize execution or discard accepted edits. The normal worker fingerprint covers the client script, so changing the installed client requires qualification.

The worker transfer handler adds forecast metadata only after the usual lease or patch operation succeeds. Both share the same actor, budget and transaction. A prediction never enters the patch payload. A rejected transfer cannot publish a forecast.

## Read the evidence

Use `check.calibration` with the project ID. The report separates tiers, risk bands and outcomes on individual checks. Review the counts of attempted and predicted candidates, measured checks, missed failures, timing coverage and actual project escapes together. Some projects may choose to predict only straightforward changes.

| Report field | Meaning |
| --- | --- |
| `proposed_misses` | A recommendation to defer a check that failed, including proposals vetoed by the policy. |
| `eligible_misses` | Failures among deferrals that fit the live policy. |
| `stricter_failures` | Failed deferred checks the agent proposed running before exposure. |
| `escapes`, `missed_escapes` | Recorded escapes attributed to the matched releases and the subset the agent also proposed deferring. Other project escapes remain visible under coverage. |
| `brier` | Mean squared error of the failure probabilities against measured check outcomes. Lower is better. A null value means no measured pair. |
| `mean_absolute_seconds_error` | Mean absolute error for checks with observed elapsed times. Missing timings are excluded and the denominator is reported. |

A later blocking pass on identical source pins can settle debt for a redeployment. It earns no forecast credit for the earlier release. A healthy release with different pins leaves the earlier deferral outstanding until it is checked. Periodic observations must come from the same deployed pins and project revision. Post-deployment checks must match the artifact. Missing logs, cached results, unresolved trials and invalidated comparisons remain separate from measured successes and failures.

The first completed, applicable periodic trace fixes the score for each release and check. If the executor stopped before returning the pins or log, that observation is unavailable. Retrying can resolve the outstanding work. A later confirmed escape still counts against a proposal to defer the check, even if the first failed measurement attempt supplied no score. A mismatched verification or release cannot earn attribution. Independent escapes still appear in project coverage. The report rechecks stored evidence on each read. Historical counts can change after an upgrade.

A low average error can coexist with serious misses. Before considering live use, compare predeclared predictions against complete independent checks on new projects, real changes and seeded defects. Separate results by severity and reversibility, account for missing observations and measure customer impact, time to confidence, recovery and cost alongside time to deploy. Any policy change requires its own authority and review. This report never activates a routing or placement rule.
