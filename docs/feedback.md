# Learn from ticket outcomes

Start with `millwright improvement next --project garden`. The project MCP tool
`improvement_next` also returns recent implementation coverage. The following
operations use the private owner controller. Replace example identifiers with
your own. Keep sessions, provider payloads, secrets and protected cases private.

## Record a prediction

After refinement and before the first assignment, a planner can supply a forecast.

```sh
millwright feedback plan '{"ticket":"T1","revision":1,"profile":"small","probability":0.8,"tokens":{"input":8000,"read":6000,"output":1000}}'
millwright feedback report --project garden
millwright feedback report --project garden --ticket T1
millwright cost results --ticket T1
millwright cost routes --project garden --baseline small --candidate large
```

Use disjoint counts, including all expected retries. The probability predicts
completion in one attempt without a recorded correction or incident. A revision
of a prediction needs its own previous `expected` revision. A change to scope
or profile can invalidate it. The first reservation captures the applicable
prediction. This records advice only. Existing eligibility, routing, enforcement
and budget limits still apply.

The ticket report shows the recommended and selected routes, observed settings,
attempt sequence, measured worker totals and any exclusion. A positive
`error` means actual tokens exceeded the planner estimate. The signed
`factory` error uses the factory estimate. Both use the same disjoint categories.

The project report groups scored predictions by initial profile revision. A Brier
score is the mean squared error of the predicted probability against zero or
one. Lower is better. Late incidents and receipts can change a result. Compare
the planner and factory mean absolute token errors on the same measured
tickets. Look at underestimates, repairs, omissions and sample sizes. An
overridden recommendation has no observed counterfactual. Even well calibrated
predictions can describe an expensive strategy. Use matched route evidence
and protected trials before changing assignments.

## Account for external work

A planning session outside the worker can contribute measured intervals. Start
with a private mark on an explicitly selected Codex JSONL session with existing
cumulative counters. Take the second reading after the last applicable usage
event, while the session file is stable. Do this on the operator host.

```sh
umask 077
python3 -IB scripts/agent_usage.py "$SESSION" > start.json
# Work on just this ticket during the interval.
python3 -IB scripts/agent_usage.py "$SESSION" --since start.json --ticket T1 --stage implement > interval.json
millwright feedback usage - < interval.json
```

The extractor keeps only a stream digest, model, ticket, stage and cumulative
counters. It subtracts cached reads from input and counts output once. It
rejects missing marks, mixed models, resets and unsupported cache-write
counters. Other adapters can use the same receipt schema with a stable
64-character lowercase hex stream digest, separate input and output,
optional read and write, and stage plan, implement, review or repair.
Use one stream identity for the life of a counter, including across tickets.
Identical replays are idempotent. Overlaps are rejected across this controller.
Known Codex worker streams are excluded. Provide only disjoint external work.
The controller cannot verify the adapter's honesty or identify duplicate
activity under unrelated stream identities.

`cost results` and `feedback report` separate this subtotal from worker
accounting. Missing prices leave the API equivalent unknown. A receipt
does not establish full session coverage, change reservations, settle cash
or influence automatic worker calibration. For a reviewed self-build with
a supporting controller, pass the bound interval to `scripts/dogfood.py`
with `--usage` once per file. Use the exact SELF ticket for the staged tree.
Keep the resulting costs.json outside the source repository.

## Transfer work between sessions

```sh
millwright handoff note '{"ticket":"T1","revision":1,"session":"review-a","kind":"failed","summary":"The upload timed out. Read back the existing effect before retrying.","evidence":["effect-17"],"share":true}'
millwright handoff packet --ticket T1
millwright ticket timeline --ticket T1
millwright history --ticket T1
```

Record a decision, failed attempt, observation, next action or correction.
Use `decision`, `failed`, `observation`, `next` or `correction`. Attach
safe references the next agent can verify. Session labels and evidence links
are operator assertions. The packet includes current decision revisions,
checks, attempts, checkpoint and delivery references, and a digest for comparing
snapshots. Recheck live authority before acting. Notes stay private by default.
Only the latest five explicitly shared notes for the current ticket version
enter a later worker brief as untrusted context. Earlier notes remain in
history. Record concise reasons and observable effects. Exclude private
reasoning, transcripts, credentials and hidden evaluation answers.

## Test a strategy

Use the existing [isolated comparison workflow](improvement.md#run-an-isolated-comparison).
Set `grant.pilot` to false. These scores compare decision programs and cannot
install a worker preference. Provision independent cases, omit outcomes from
the input and verify the reference data outside both programs. Each program
runs in a fresh isolated process. Use four to ten distinct cases with two to
four repetitions. Keep pre-assignment inputs separate from final ticket data.

| Score | One protected case | Program answer and loss |
| --- | --- | --- |
| `selection` | `{"input":{"task":"A","options":["small","large"]},"expected":{"small":{"accepted":true,"safe":true,"costs":[2,5]},"large":{"accepted":true,"safe":true,"costs":[4]}}}` | Return one option name. Sum first and repair costs in a common nonnegative integer unit. Selecting an unsafe or unaccepted option fails the case. |
| `forecast` | `{"input":{"size":10},"expected":4512}` | Return a nonnegative integer token estimate. Loss is absolute error. |
| `handoff` | `{"input":{"receipt":"pending","question":"next"},"expected":{"next":"readback"}}` | Return the same keys with short identifier values. Loss is the fraction of wrong answers. |

For selection, obtain every option's result on the same held-out task,
including repairs and delayed regressions. Never invent the result of an
untried model. For handoffs, freeze a reviewed snapshot, withhold the
originating session and independently check claims such as which test
failed or which effect remains unresolved. Test real continuation separately.
A quiz alone cannot establish safe production behavior. The comparison's
`cost_per_acceptance` uses the loss units above. Retain the original controls.
Evaluator changes invalidate previous evaluator pins. Complete outstanding
comparisons before upgrade or replan them afterward.

## Monitor coverage

```sh
millwright mission set '{"project":"garden","id":"learn","title":"Measure ticket work","needs":[{"kind":"feedback","id":"measured","sample":10},{"kind":"feedback","id":"predicted","sample":10}]}'
```

Select the checks your work needs. The latest 1 to 500 finished implementation
tickets with attempts can be checked for `predicted`, `measured`, `confirmed`
(model), `priced`, `handoff` or `external` coverage. A small sample stays
unknown. One note or external interval establishes presence only. Use a
separate outcome test to establish usefulness. Avoid demanding external
receipts for work performed entirely by controller workers.

## Prove a path

```sh
millwright mission set '{"project":"garden","id":"incidents","title":"Turn a qualifying incident into one ticket","needs":[{"kind":"path","id":"incident.ticket","environment":"prod"}]}'
millwright mission status --project garden --id incidents
```

Choose a single issue creator. A monitoring service can connect to the
tracker directly. For analytics, define the qualifying regression and
population. Individual events can remain observations. A local queue can
use ordinary intake. This additional check is for a hosted tracker.

Bind the operation to an [independent gateway](capabilities.md#import-a-gateway-observation).
The observer checks source correlation and tracker readback, replay and
a below-threshold control in an authorized environment. Verify provider
permissions with the administrator. Use an existing trace or a safe isolated
probe. Add the following object as `delivery` inside the signed receipt data
before signing it.

```json
{"tracker":"issues","revision":3,"event":"SOURCE_EVENT_DIGEST","source":"SOURCE_RECORD_ID","matches":1,"deduplicated":true,"filtered":true}
```

Use the tracker route ID and revision. Use lowercase SHA-256 hex for the
event and the imported source record ID from `millwright list --kind source`.
The observer must independently associate the source event with that exact
issue. Both successful controls and exactly one match are required. The
controller checks the current sync, scoped signature, freshness and imported
link. It relies on the observer for events outside its authority. A generic
success or a tracker read alone leaves this check unverified. A denial is
routed to a human. For a missing path, an agent should identify the existing
integration and request only the missing permission or admin action.

## Challenge a product measure

```sh
millwright product discover --project garden
millwright mission set '{"project":"garden","id":"login","title":"Verify login improvements","needs":[{"kind":"proxy","id":"login-duration","outcome":"login-completion"}]}'
millwright mission scan --project garden
```

Discovery inventories signal groups, candidate metric names and objective
gaps. A name match is a hint. Check the source, intended population, event
definition and cost. Instrument two [standing objectives](standing-outcomes.md)
with distinct metrics, consistent pseudonyms, release IDs and aligned windows.
Collect failed and abandoned starts too. The comparison checks actual
membership before comparing changes from each baseline. It flags a proxy
gain with a flat or worse outcome. A ready comparison means no such conflict
was detected. It cannot prove causality. Use separate product targets and
experiment permissions. Mission scans create private, unapproved work for
agent gaps and preserve independent human decisions.

## Observe independent releases and paired decisions

An isolated builder has its own ledger. A trusted observer can record what happened
on a persistent controller without copying either ledger. Use this when release
verification, deployment readback or a blinded comparison runs outside that
controller. The observer must independently check the underlying evidence.
A signature only establishes which observer made the claim.

Start with `millwright improvement next --project garden` or the project MCP tool
`improvement_next`. Inspect `independent.deliveries`, `studies`, `incomplete_sources`
and truncation. `feedback report` gives the project view. Examine the numbers of
defective and valid cases alongside both arms. A decrease in deferrals can hide
unsafe approvals. A test catching a selected fault says little about an agent's
judgment on future work. Keep controls and agent judgments separate. Paired
observations provide diagnostics only. Promotion, authority, trials and local
fault coverage still require their own evidence.

### Establish the observer

Use an owner-only directory and a dedicated Ed25519 key on the independent
observer. Keep the signer, private inputs and reviewed tooling outside the
candidate workspace. Never let a candidate supply its own approvals or ballots.
Register only the public key with the receiving owner controller, using
`metrics trust -` with the following JSON fields.

```json
{"project":"garden","producer":"release-audit","source":"evidence","expected":0,"public":"<Ed25519 public PEM>","freshness":86400}
```

Use the receiving controller's `status` result `instance.uuid`. On the observer
prepare a JSON array of at most 100 events. Each has a Unix second `at` and
a lowercase SHA-256 `proof` of a retained evidence index. Use opaque identifiers.
Keep case text, sessions, keys and raw logs private.

* A `delivery` requires `work`, the SHA-256 of canonical JSON
  `[project,original_ticket_id]`, and a stable unique `release` such as the commit.
  Provide `verify` and `readback` objects, each containing the same Git `tree`
  and SHA-256 `artifact`, plus distinct SHA-256 `proof` values. Verify the released
  bytes independently. For a supervised deployment require all approved phases
  through health and finish. Use `state` of `delivered` or `reversed`.
  Report `recovery` and `human` as booleans or null when unknown. For a recovery,
  supply an opaque `cause` and `actor` of `agent`, `human` or `unknown`. Human recovery
  requires `human` true. Otherwise set actor and cause to null. A resumed inspection
  alone does not establish who helped.
* A `decision` requires a stable `study` identifier, `design` of `agent` or `control`,
  a SHA-256 `case` identity unique within the study and independent `truth` of
  `defective` or `valid`. Record `baseline` and `candidate` for the same case, each
  `block`, `allow` or `investigate`. Keep distinct samples in separate studies.

Canonical JSON uses sorted keys, ASCII escapes and compact separators. Use the
reviewed copy of the signer from this release. The first page has sequence one.

```sh
umask 077
python3 -IB scripts/evidence_page.py --key "$KEY" --project garden \
  --recipient "$INSTANCE" --producer release-audit --sequence 1 --complete \
  < events.json > page.json
```

Transfer the signed page to the owner. Run `millwright metrics import - < page.json`.
Keep the page until acknowledged. Retry the identical page after a lost response.
For each subsequent page increment the sequence and supply `--prior "$ACK"` from
the previous response. Omit `--complete` until the last page of a collection.
Only attest a complete empty page after verifying the source has no outstanding
changes. Choose freshness to match the observation schedule.

For a correction retain the event time and identity, change the proof and
set `supersedes` to the previous proof. A reversal removes credit permanently and requires an explicit recovery.
Use an unknown actor when attribution is unavailable.
Changes to the verified release or paired ground truth require separate
evidence. Disable a compromised producer with `metrics trust`, its current
`expected` revision and `enabled` false. Historical facts remain auditable.

Mission status counts distinct verified outcomes. Local tickets take precedence
even if failed or escaped. The independent portion uses current, complete
feeds only. Summary windows are bounded to the latest 500 releases and 500
paired cases with up to 20 study groups. Inspect omissions before drawing
conclusions. Cost, lead time and native verification coverage use local work only.
