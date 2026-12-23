# Act on measured losses

Use `millwright improvement next --project garden` or the project-scoped MCP tool
`improvement_next` at work selection. This read returns a bounded sample of observed
outcomes, costs and delays, the local projection's completeness, prior decisions, remaining
capacity and resumable trials. Supply an inclusive UTC second in `since` to narrow
the signals. An empty sample cannot establish zero overhead. One unusually slow
case can be worth investigating even if the objective currently holds.

The controller samples up to 50 recent records **per metric** within the retained
window. Frequent CI updates cannot push a rare safety miss out of another
series. Each signal reports its unit and whether older matching records were
omitted (`bounded_sample`). The top-level flag means at least one series was
truncated. Use `metrics query` for a larger window. Signals with observed misses,
escapes, rescues, uncovered defects, incidents, deployment failures, rework or
failed verification or acceptance appear first. Within each group, the latest
observation determines the order. Decide what deserves investigation using the
project objective and evidence. A count, a dollar and a second have no common
scale.

Use `millwright metrics explain --project garden --ref "$REF"` to inspect a
signal's evidence. Compare equivalent work with `metrics query` and
`metrics compare`. Several checks on the same source tree may have different
verification requirements. Their combined time is **not a savings estimate**.
Review missing costs and unfinished work before attributing a change to a
particular method. A permission gap or poor coverage can justify stopping here.

## Run an isolated comparison

Only a trusted owner or an explicitly delegated controller operator can provision
and run an intervention. A measurement, a suggestion, an MCP read or a worker
credential grants no execution rights. Keep expected results, holdouts and
spending authority out of both candidate programs. Never let a worker select
its own scoring cases or approve its own result.

With a hosted tracker, sync before starting a comparison. Each slice still
requires a complete snapshot from the last five minutes. The controller
reserves its own internal evaluation ticket without creating a second
issue. It leaves the source ticket and its permissions unchanged. Ordinary
work still requires an issue. A caller cannot turn a submission into a
protected evaluation by setting its role or supplying an instrument.

Use an existing source ticket in the project to bind the work class. Enroll
two different isolated evaluation profiles as described in [executable comparisons](economy.md#running-executable-comparisons-automatically).
They must use pinned images with no network, credentials, metered provider,
volume or subscription quota. Both programs receive the standard JSON input
with `work`, `guidance` and `parameters`. Only the supplied case input goes in
`work`. Return one JSON answer. Synthetic cases must contain no client secrets.

For example, compare two orders for validating an issue reference and parsing
source. Use `elapsed` for controller-measured wall time including container startup.
Give each case an exact expected answer. A valid case with `max_extra_seconds`
is independently graded and excluded from the primary speed comparison.
Exceeding that allowance on any repetition stops the experiment. The alternative
`distance` score uses the route case format in the linked instructions and
independently rejects omitted stops.

The following example assumes both validators, a current source ticket and
independent cases are already available. Use a private directory. Substitute
the metric associated with the actual receipt.

```sh
umask 077
jq -n --arg ref "$REF" --arg ticket "$TICKET" --argjson until "$EXPIRY" \
    --slurpfile cases held-out.json '
  {project:"garden",ticket:$ticket,metric:"check.seconds",ref:$ref,
   hypothesis:"Check the issue link before parsing the source",
   baseline:"parse-first",candidate:"link-first",score:"elapsed",
   cases:$cases[0],repeats:2,minimum:0.8,
   grant:{automatic:false,pilot:false,seconds:340,until:$until}}' > trial.json
millwright improvement plan - < trial.json
```

The default is a read-only preview. Review the pinned inputs, grant,
expiration, minimum gain and maximum worker seconds. A duplicate returns the
existing record without adding a run. To bind the exact preview within an
existing grant, pass its digest in `approve`.

```sh
jq --arg approve "$DIGEST" '. + {approve:$approve}' trial.json | millwright improvement plan -
millwright improvement run --id "$ID" --expected "$REV"
```

* Supply 4–10 distinct inputs with at least four primary cases and 2–4
  repetitions. Each slice reserves both arms for one case under normal
  [cost limits](economy.md). The plan's ceiling is the case count times
  `(12 × repeats + 10)` seconds. No subscription or API charge is authorized.
  The image must already be installed. Do not run on billable capacity outside
  the approved budget.
* Each invocation takes one case, grades it, settles its reservation and
  releases the worker slot. Read `improvement next` again and use the current
  revision until the state leaves `prepared`. Stable request IDs protect
  against transport retries. After a session change continue with the first
  unfinished case. If the controller lost the receipt mid-execution, wait for
  the lease to expire. A tick, `recover` or `learning.scan` records the plan
  as `unavailable` with reason `unconfirmed_attempt`, even during a pause.
  The interrupted case consumes its reservation. Completed batches stay on
  the plan. No replay or extra budget is granted.
* `automatic:true` allows one bounded slice on an idle, unpaused autonomous
  tick, with a one-minute cooldown across automatic interventions. Ordinary
  work takes priority. Manual operation still allows explicit runs. The
  scheduler does not provision new grants, start a model or publish changes.
* An incorrect answer, guard failure, outdated evaluator or changed observation
  stops the comparison. The protected judge treats each input as one
  independent case, computing the mean paired relative gain and an approximate
  two-standard-error margin. Acceptance requires the lower bound to meet the
  registered minimum (at least 5%) and no increase in cost per accepted primary
  result. An uncertain result preserves the baseline. Include valid-case costs
  and the cost of trials when measuring subsequent realized gains.
* `pilot:false` leaves even accepted findings as offline evidence. Use this
  mode for check ordering. With `pilot:true`, a qualifying comparison can
  authorize a local **route preference** for the ticket's work class, only
  while both the existing pilot and grant permit. The normal profile and
  ticket restrictions still apply. A pilot cannot replace an active choice,
  promote code, edit checks or give a ticket execution authority. The existing
  route monitor checks cost and observed outcomes after the first use. A
  delayed defect, regression, changed method or expiration can reverse it.
  Read `cost routes` for matched costs and inspect the choice's stage before
  reporting a live improvement.
* To cancel future cases or remove this trial's preference, use
  `millwright improvement withdraw --id "$ID" --expected "$REV"` between
  slices. An in-flight evaluation must settle before withdrawal. No other
  intervention's preference can be withdrawn through this command.

A grant to test a method never overrides the separate [standing objective](standing-outcomes.md)
permissions to change a project or expose users. Verify any product impact
on new eligible work. Include human effort, total capacity and unpriced work.
Do not report autonomous improvement from a replay alone.

## How many checks reveal a problem?

For check ordering, try `score` set to `discovery`. Prepare held-out changes
with independently verified findings. For each finding, record which checks
would expose it. Use zero-based indices into the list of visible probes. Here
is one case from a hypothetical comparison.

```json
{"input":["format","integration","access","schema"],"expected":[[1,3],[2]]}
```

The program sees only the four probe descriptions in `work`. It must return all
indices exactly once. The controller keeps `expected` private. Integration and
schema detect the same fault. Access detects a second fault. In order
`[0,1,2,3]`, the first hits occur at positions 2 and 3, for a mean of 2.5 checks.
In order `[3,2,1,0]`, they occur at 1 and 2, for a mean of 1.5. Lower is better.
The second hit on the same fault earns no extra credit. Omitting even a check
that detects nothing fails the case.

Supply 2–128 probes and 1–128 distinct, nonempty detection sets per case.
Collapse identical detection sets before comparing. Use at least four distinct
cases. The score assumes equal weight per set within a case and a fixed
relationship between probes and findings. It cannot measure missed faults that
no probe detects, the cost of each check or production impact. Keep mandatory
checks, include rare high-impact cases, and compare coverage, resource use and
subsequent escapes separately. Start with `pilot` set to `false` for offline
evidence. The same scorer is available as `metric` in `learning.register`.

## What did case evidence change?

We compared check summaries and [named case observations](ticket-refinement.md#which-example-ran) in two small, blinded trials on local programs. Before scoring, we froze the cases, independent behavioral oracles, decision rules and reviewers' answers. Two reviewers per trial saw opposite views of the same executions, with the assignments balanced. Each could recommend proceeding, stopping or investigating. A useful approval signal had to catch more defects without extra incorrect stops or default CI jobs.

| Decision | Trial 1 summary | Trial 1 cases | Trial 2 summary | Trial 2 cases |
|---|---:|---:|---:|---:|
| Stopped a defective change | 4/16 | 4/16 | 10/15 | 10/15 |
| Recommended proceeding despite a defect | 0/16 | 4/16 | 0/15 | 0/15 |
| Stopped a good change | 0/8 | 0/8 | 0/5 | 0/5 |
| Recommended proceeding on a good change | 0/8 | 4/8 | 0/5 | 0/5 |
| Asked to investigate | 20/24 | 12/24 | 10/20 | 10/20 |

The first trial used 12 changes from four families, each with two probe choices. Several partial fixes passed the selected example. More detail encouraged reviewers to proceed on four of these. That development build included generated metadata on one side. The checks never read it. The second build excluded generated inputs on both sides and stated the limited scope of the examples.

The follow-up used 20 new changes in five families. In both views, the original probe caught five defects and an independently chosen neighboring example caught five more in the same command. The remaining five passed both examples. Given three possible next probes, reviewers chose one exposing the defect in 7/15 cases with the summary and 15/15 with details. Among the five defects that still passed, the gain was one choice, from four to five. The two trials used different samples and cannot isolate the effect of the wording change.

The trials ran 48 and 40 local checks, with no retries, manual interventions or additional CI jobs for either view. Reusing the same base across isolated controllers repeated 16 and 15 baseline inputs respectively. Host CLI process CPU totaled 42.63 and 36.30 seconds, including 3.33 and 2.82 seconds reading the candidates' evidence. These figures exclude model inference and most container overhead.

Neither trial earned broader use for approval. The comparisons remain optional diagnostic evidence. The samples are clustered, the diagnostic choices were curated and neither trial measured production outcomes. Reproduce the boundary failure, repair, stale evidence and mutation controls with `test_case_evidence` and `test_case_observation` in the installed suite. These executable examples test the mechanism. Independent reviewers may make different decisions.

## Verify locally

Run `PYTHONPATH=tests python3 -B -m unittest -v test_improvement` with the
pinned Python image from the Makefile. The cases run local programs in isolated
containers. They check actual reordered validators, an independent route
comparison, duplicate suppression, continuation across controller invocations,
corrected measurements, refusal of a shortcut, idle dispatch and withdrawal.

## Learn from independent decisions

Review [paired observations](feedback.md#observe-independent-releases-and-paired-decisions)
on `improvement next`. Look at unsafe approvals and valid work blocked before
interpreting a drop in deferrals. Check whether a better result on selected cases
holds for a new group and whether it required additional recovery. A test
exposing a known failure and an agent acting on that observation answer different
questions. Examine the receipt behind each claim before changing a default.
