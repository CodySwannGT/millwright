# Maintain a standing outcome

A ticket can close while its objective stays active. Choose a result worth maintaining, a trustworthy source and the conditions that must remain safe. The controller checks the evidence across releases. Agents can choose how to investigate. Monitoring uses the existing ledger, scheduler and mission queue. It needs no model call, push hook or additional service.

## Choose the population

This example asks whether at least 90% of eligible booking starts become paid bookings in an hour. It uses the latest day of fully observed starts. Supply real values and an approved source for your project.

```sh
millwright objective set '{
  "project":"garden","id":"booking","source":"backend","cohort":"standard",
  "metric":"paid","denominator":"starts","direction":"maximize",
  "baseline":0.86,"target":0.9,"min_sample":50,"freshness":7200,
  "window":3600,"standing":{"seconds":86400,"statistic":"rate"},
  "privacy":"Pseudonymous subjects only","guardrails":{"complaint":0},
  "stop":"Withdraw a treatment on a complaint"
}'
millwright objective result --id booking --history true
millwright mission status --project garden
```

* **Rates** use the existing [attribution events](economy.md#objectives-and-local-feedback). Each subject and release has one first exposure. The attribution window allows time to convert. For a rate measured at time T, include first exposures after T minus both windows and up to T minus the attribution window. Eligibility and capacity can predate the boundary. Missing exposures, unmatched exposures or incomplete denominators prevent a win. An in-flight exposure does not count as a failure. Refunds can correct earlier observations. Guardrails apply immediately, including while outcomes mature.
* **Numeric measurements** use `mean`, `sum`, `min`, `max`, `p50`, `p95` or `p99` with `window` zero. Send one nonnegative `amount` per subject and release, with event kind equal to the metric. Emit a separate guard event for each violation. Percentiles use nearest rank. The denominator is the observed sample count. See the [working CI adapter](ci-baseline.md#observe-a-standing-job-duration-objective).
* **Freshness** limits the age of the latest completed exposure or numeric sample. A recent complaint cannot refresh old successes. The result reports the observation boundaries and minimum population evidence. Use `--history true` for the cumulative estimate for this definition. Treatment evidence stays bound to its own experiment and release. A current miss does not establish that the most recent change caused it.

## Supply observations

A trusted adapter can append a batch through `objective.record`. The example supplies one complete observation for revision 1. Use stable event IDs per definition, distinct pseudonyms and the actual UTC event time in Unix seconds. Never place credentials or direct identifiers in these fields.

```sh
python3 - <<'PY' | millwright objective record -
import json, time
start = int(time.time()) - 3700
events = [dict(id="visit7-" + kind, subject="visit7", release="r27",
               source="backend", cohort="standard", kind=kind, at=start+delay)
          for kind, delay in [("eligible",0),("exposure",0),("starts",0),("paid",300)]]
print(json.dumps(dict(id="booking",revision=1,events=events)))
PY
```

An adapter can add `observation` to say how reading the source went: `{"state":"complete"}`, `{"state":"gap","after":ID,"before":ID}`, or `{"state":"failed","reason":CODE}` with no events. The first two can carry `newest_could_not_start` with the ID of the newest run when it failed before it did anything. `health` shows that, a gap and a failure, so a source that cannot be read does not look like a quiet one.

Reusing the same event ID with changed contents fails the whole batch. New source data reconciles the affected objective immediately. A running controller also revisits due projects on scheduler ticks. These checks evaluate local evidence. Connect an approved producer for new events or invoke the adapter from an existing trusted operator routine. No credentials travel to a worker.

## Investigate and verify recovery

An adequately measured miss produces `objective_drift`. A protected limit takes precedence as `guardrail_breach`. Missing observations, stale evidence or too few completed cases cannot demonstrate recovery. Read-only `mission status` and project-scoped MCP `mission_status` show the reason. Use `mission scan` to reconcile manually.

The controller maintains one private proposal per unresolved standing objective revision. It grants no write scope. Recurring reads and duplicate events reuse the proposal. When the target holds again, the controller cancels untouched proposals and preserves edited work. A subsequent breach can start another investigation. Replace the entire definition using its current `expected` revision to change a target or stop rolling checks by omitting `standing`. A new revision needs new observations. Historical revisions remain available with `objective result --id booking --revision 1`.

When optimizing several outcomes, set `"protect":["reliability"]` inside the lower-priority objective's `standing` object. Each named objective must already be standing in the same project. Cycles are refused. A missing or missed higher-priority target blocks dependent experiments. Observed breaches can withdraw an affected canary under its original grant. Separate [experiment permissions and independent evidence](economy.md#objectives-and-local-feedback) still govern implementation, exposure and adoption. Routine unrelated work stays independent.

## Optional advisory wake-up

With explicit delegation, add an `advisor` object inside `standing`. Supply a `profile` ID, pinned profile `revision`, expiration `until` in Unix seconds, total call `limit` for this objective revision and per-call `seconds`. Use an approved unmetered foreman profile. For example, an owner could delegate up to three 60-second investigations within an existing approved period.

An unpaused autonomous installation can then queue one consultation on a verified miss or guardrail breach. The grant reserves a slot against its limit when the task is queued. The worker gets an advisory brief and writes a recommendation with uncertainty. It receives no source checkout. Normal scheduling, qualification, project restrictions and budgets still apply. A rotated profile, changed objective, expired grant or resolved incident invalidates the pending wake-up. Manual controllers keep the proposal available for review.
