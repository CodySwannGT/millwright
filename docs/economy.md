# Costs, evidence and learning

The operator commands below use the same authority and request ledger as ticket dispatch. Run them through the CLI on a disposable installation. The executable cases in `tests/test_economy.py` include complete payloads and cleanup. Use the Docker image and browser described in [delivery](delivery.md).

```sh
PYTHONPATH=tests python3 -m unittest -v test_economy
```

## Forecasts and limits

```sh
millwright project.create '{"id":"lab","policy":{"themes":["light","dark"]}}'
millwright quote '{"project":"lab","title":"Let customers join a waitlist","kind":"feature"}'
millwright cost.policy '{"id":"factory","mode":"economical","limits":{"cash":0},"prices":{"patch":{"input":2,"output":10,"read":1,"source":"fictional","date":"2026-01-01"}},"templates":{"feature":{"input":5000000,"output":500000}}}'
millwright quote '{"project":"lab","title":"Let customers join a waitlist","kind":"feature"}'
```

A quote creates a durable forecast and leaves the work queue untouched. The first request has no rates, so it returns an unpriced range. The second uses the illustrative contract counts and rates. It yields a $15 central API equivalent with a $24 upper estimate and zero metered authority. The offline patch tool itself uses zero model tokens. Prices are USD per million tokens. Use your own approved published rates and dated sources for budgeting. For an update, supply the prior record revision in `expected`. The project policy uses the project's identifier instead of `factory`.

Intake records the original forecast on the ticket. Refinement appends revisions. The first claim freezes execution scope and rates. `cost.results` reports `variance` against execution scope and `intake_variance` against the original plan. For a split feature, `remaining_usd` sums the full active leaf plans. `projected_usd` adds measured spend once. This conservative projection can overstate partly finished work. Unpriced or missing work leaves the affected projection unknown. Empirical calibration becomes eligible after eight completed comparable tickets with complete coverage. The training prefix and chronological holdout use the same area, role, scope, risk, dependency count, task kind, project and initial profile revision. The sample excludes corrected work and incidents. Each sample includes all its retries. A candidate median must improve mean absolute error by over 10% on the holdout. Corrections, cancellations, late usage and subsequent withdrawn outcomes can change that decision. A historical upper bound uses a training quantile. Small samples, changes to the workload, model aliases and repeated evaluations on growing history limit the inference. No coverage guarantee follows from this heuristic.

Use `cost.list` with optional `ticket` to inspect routing alternatives, excluded profiles, limits and settlements. `cost.results` takes a ticket ID and optional `family:true`. Family totals include descendants once through their reservation scope. Cash enforcement intersects the factory, project, ancestors and ticket ceilings, independent of any estimate. Each level defaults to zero new cash. Metered dispatch also needs a provisioned hard cap and a separately authorized coding profile. Verify that the declared external enforcement exists before granting access. In a live deployment, the actual provider is responsible for enforcing it. A missing terminal receipt keeps the maximum committed cash reserved. The other dimensions are elapsed seconds, compute slot-seconds, quota units, storage bytes, and experiment attempts. Configure modes economical, balanced, performance, high-assurance, adaptive or custom. For custom routing, `weights` scales expected cost, elapsed seconds and quota fraction. A ticket's `profiles` list bounds the choice. Profiles can supply `acceptance`, a probability greater than zero up to one. Expected cost through acceptance uses the reciprocal of that probability. Critical, high-risk and high-assurance work adds another failure-risk penalty. Unspecified probabilities use a neutral multiplier and carry unknown confidence. Inspect the alternatives alongside the scores. Role, tools, identity exclusions, minimum quality, quota, expiration and mandatory model or effort settings filter routes first. Only profiles still eligible can win a learned preference.

Usage measurement preserves individual receipts. The following delayed receipt records cache-inclusive input. Reusing the source with different data is rejected. Replace a prior receipt with a new source and `usage.replaces`. Replacements form a chain. Correct the latest source, since a second replacement of the same source is rejected. The system reserves the terminal receipt name. Inspect `category_coverage` and `inferred` for partial measurements. Cumulative measurements use a monotone `sequence` within each stream and model. A child already counted by a parent carries `included_in` with the parent's source identifier.

```sh
millwright cost.usage '{"attempt":"ATTEMPT","source":"usage-7","usage":{"model":"patch","stream":"session","sequence":7,"input":7000000,"read":1000000,"includes_read":true,"output":550000,"cash":0,"fee":0.5}}'
millwright cost.results '{"ticket":"TICKET","family":true}'
```

Absent or inferred counts remain outside measured totals. Always inspect unknown coverage, missing sources and outstanding cash. CPU, artifact growth and provider-specific quota consumption require reliable meters. Admission rejects a storage reservation below the tracked checkout size before cloning. Checkout, worker output and commit boundaries check logical file sizes against the reservation, including local Git metadata. Settlement charges the observed peak or a larger reported value. These checks operate at boundaries. A temporary workspace can grow between measurements. Lease expiration, local pressure checks and Docker workload limits also apply. They do not enforce a per-project filesystem quota on the controller. Reserve operational headroom. The scheduler does not infer a monthly subscription balance, a utility bill or the cost of future production traffic.

## Product capacity

`capacity.set` registers an independently authorized floor, maximum, per-slot row rate, expected startup delay and cooldown. The local executor partitions inventory imports across that many threads, then verifies cleanup and stores a content-addressed merged snapshot. Use `capacity.sample` for measured arrivals, database saturation, health and optionally remaining rows with a Unix deadline. Missing measurements freeze admission, saturation defers new imports, and a failed adjustment restores the prior allocation. Three low-demand reports outside cooldown make reduction eligible. The controller scales the included local job executor only. An operator must measure and provide the original service floor and rates.

```sh
millwright capacity.set '{"id":"imports","project":"lab","floor":1,"max":2,"rate":8,"startup":1,"cooldown":60}'
millwright capacity.sample '{"id":"imports","arrival":10,"saturation":0.3,"healthy":true}'
millwright capacity.import '{"id":"imports","job":"batch-1","rows":[{"sku":7,"quantity":4},{"sku":7,"quantity":2}]}'
```

## Checkout replay

`test_economy.Economy.test_j4_replay` delivers an appointment change, looks up its actual Git revision and supplies a minimized stock-query sample. `diagnostic.capture` accepts ticket, release, revision, size, queries and count. Exclude private fields before transmission. A diagnostic binds verification to a comparison. The managed product uses Python with SQLite. Its inventory, order and payment stores and delayed callbacks stay inside each disposable workload. The distinct cart size, turnover, latency, retries and test concurrency are synthetic.

For inspection use `run` with `until:"commit"`, then call `reproduce` with the diagnostic record ID, ticket candidate's `bases.app` in `base` and `pins.app` in `candidate`. Optional sizes, seed, runs and latencies change both arms. The probe runs affected, integration-base and candidate code in alternating order and repeats on clean stores. It compares query scaling, totals, payment attempts, effects, reservations, overlap, declines and latency. Each arm reports median, p95, sample count and population standard deviation, with raw observations referenced by hash. The criterion requires per-item stock lookups on both earlier revisions, one candidate query, at least 20% reduction in the largest cart median under injected latency, and intact correctness in both rounds. A different mechanism, missing substitute or failed build leaves the claim unresolved.

`reproduce` with only `bundle` replays the preserved inputs in clean containers without the original worktree. A restored controller needs the same package, protected artifacts and pinned Docker image. The local release gate reads the comparison and validates the inputs and evidence again. For a suspended inspection use `run` with the current ticket and the attempt fence in `continue`. A locally verified comparison leaves exposure pending. Use `release.observe` with trustworthy deployment observations and separately evaluate the business objective.

Two long-lived application subprocesses submit SQLite operations over JSON pipes. The parent owns the timed connections, query trace and final inspection of the payment and inventory stores. Each arm crosses warm and cold caches with one and two callers, alternating normal and lost-receipt payments across repetitions. The controller recomputes expected results and validates dimensions before issuing a verdict. The isolated container still shares a filesystem among its processes. This proof does not establish production latency or defend against every deceptive workload. The app has a stateful SQLite payment substitute with lost receipts, reorder and decline tests. These tests establish no provider compatibility, exact production latency, or crash-safe distributed transaction across independent services.

## Objectives and local feedback

An objective has a project, metric, cohort, denominator, source, privacy rules, baseline, attribution window in seconds, minimum population, guardrail limits and stop criteria. `objective.set` writes a dated revision to the private intelligence repository. `objective.record` takes the objective ID, revision and events. Each event carries a unique ID, pseudonymous subject, cohort, source, kind, release, event time in Unix seconds and optional amount. Use a trusted backend adapter to supply approved aggregates or synthetic fixtures. Never put private identity into identifiers. Store capacity separately, set `weighted:true` for sums, and look up outcomes with `objective.result`. Attribution joins eligible, exposed subjects on release and treatment. All subjects must have denominator evidence before the outcome can qualify for promotion. A positive window bounds successful outcomes after each first exposure and waits for the entire window to mature. Zero disables the upper cutoff. Later corrections can still reverse a prior success. Clicks cannot stand in for completed visits. Zero capacity leaves the rate undefined. Delayed refunds change the tally. A complaint over the bound withdraws affected experiment permissions.

A standing `grant` can name parameter ranges, protected promises, a scope, trial limit, expiration, cohort exposure maximum, minimum gain and separate investigate, change, expose and adopt permissions. `learning.scan` opens normal tickets for competing endpoints under proactive delegation. `experiment.start` supports directed evaluation. The evaluator takes paired holdout results from a trusted independent harness. Present each case and repeat once, with the same inputs and budget, actual attempts, acceptance and guardrail observations. Only the controller accepts evaluation data. At least eight pairs with four distinct cases and at least two repetitions per case are required. The lower gain estimate subtracts two standard errors across case means. Imported observations can prevent adoption, restrict a failing route or restore guidance. Positive imports alone cannot promote an experiment or route, remove guidance or clear a drift restriction. A regression on a critical case disqualifies a winner. A grant may include approved `plans`, each with `parameter`, `value` and `edits`. These identify specific bounded implementations. A successful protected executable trial authorizes the unchanged matching plan when exposure authority exists. Without a plan the experiment ticket remains unauthorized pending an actual implementation. An evaluation does not attest that unrelated code implements a plan. Keep the normal independent delivery checks and bind the plan to the same method being evaluated.

For a local product with a previous release, deliver the ticket under its regular checks. The resulting canary starts at up to 5% and expires within the grant. A healthy `release.observe` records technical evidence without widening exposure. Read the experiment for its release identifier, start time and revision. When calling `objective.record` or `objective.result` pass the experiment ID in the top-level `experiment` argument. Each trusted source event must carry the bound release and occur after the start. General objective evidence stays separate. Increasing exposure via `experiment.expose` requires fresh health, adequate measured benefit, intact protected proof, the correct cohort and adoption authority. A bounded adoption remains a canary within the grant. `experiment.reverse`, an attributed guardrail breach or a reversed measured benefit withdraws the decision and rolls back its current deployment. The synthetic outcome adapter does not independently authenticate real customer interactions.

Run `test_economy.Economy.test_j6_trials` to exercise a provisioned route algorithm on protected inputs, deliver its patch on the same disposable installation, verify refusal before measurements, expand actual exposure to 25%, and confirm deployment recovery on a complaint.

`learning.add` stores a scoped optional lesson linked to a ticket and case. A successful non-offline launch records bytes supplied. This measures inclusion, not whether a model used the advice. Idle maintenance runs authorized casebooks and opens a review ticket for uncovered due guidance. Unless explicitly bounded by `runs`, guidance casebooks repeat over the approved interval for up to twelve runs. Supply new cases and authority after exhaustion. `learning.compare` evaluates a route or guidance-removal trial. A supported removal deactivates the lesson and an observed regression restores it. `learning.drift` limits a profile on the implicated work class. A missing instrument returns unavailable. `learning.status` summarizes daily throughput by latest ticket update, interruptions, environment states, schedule stages, scoped restrictions, queue age, retries, occupancy, incidents, missing usage and corrections. The owner controls the integrity and provenance of input trials. The software does not generate general model replays on its own.

`learning.report` compares the rendered button on original and affected Orchard releases using offline Chromium. Supply the project, surface, theme and approved RGB expectation. Optionally identify specific release IDs in `first` and `current`. A new preference uses `intent:"preference"`. Project policy can supply default themes and protected exceptions. To establish a historical mismatch, link either the structured design or an exact ticket acceptance such as `Rendered dark sign-in background-color rgb(179, 38, 30)`. Multiple matching commitments need an explicit release. An unsupported expectation remains unconfirmed. A correction keeps the earlier evidence while excluding a mistaken completion from calibration. The supplied rendered diagnosis covers the sample sign-in component, without generic inference over arbitrary application surfaces.

## Private contribution path

Sharing is off initially. An owner can enable `learning.sharing` and use `learning.propose` for a generic topic in the allowlist (timeout, contradiction, routing or pagination). It emits an Ed25519-signed synthetic proposal with no free-form project text. Transfer through an approved private channel. Independently authenticate the sender's `learning.identity` public key, register it with `learning.trust`, then provide the proposal and destination project to `learning.receive`. A valid signature allows deduplication into an untrusted investigation ticket. Only normal verification and separate platform signing can authorize release. Receiving platform updates requires no contribution grant.

## Running executable comparisons automatically

To test a real local method, enroll authorized, unmetered external profiles and register a protected casebook with `learning.register`. Both profiles need permission for the evaluation role. Require no credentials, volumes, network or metered quota. The owner keeps independent expected results in controller storage. Registration pins the profile revisions and evaluator program. The example below tests optional guidance against the same method without it. Replace the expiration and identifiers with the authorized values. Use a lesson linked to a ticket where that profile has actually received the guidance.

```json
{
  "id":"sum-review",
  "kind":"guidance",
  "lesson":"style",
  "baseline":"local",
  "candidate":"local",
  "metric":"context",
  "due":0,
  "until":1800000000,
  "runs":3,
  "interval":604800,
  "cases":[
    {"input":[2,4],"expected":6},
    {"input":[-3,7],"expected":4},
    {"input":[9,1,2],"expected":12},
    {"input":[0,0],"expected":0}
  ]
}
```

The CLI accepts the document on stdin with `millwright learning.register -`. Idle autonomous scans select one due casebook at a time. Use `learning.scan` to exercise this without enabling autonomous work or `learning.run '{"id":"sum-review"}'` for an immediate authorized run. The controller opens a maintenance ticket, reserves the execution slot and a bounded experiment, releases its database lock during execution and checks the assignment fence, profile revisions, evaluation program and target between invocations. Each arm runs separately with one isolated, networkless Docker process per input and repetition. An interrupted run consumes the reserved attempt. Inspect `list` for kinds `suite` and `evaluation` and register a new revision after diagnosis.

The executable receives JSON on standard input with fields `work` (the held-out input), `guidance` (a list of optional instructions) and `parameters` (the scoped treatment for a product experiment). Return one JSON answer on stdout. A dual-purpose profile can also handle ordinary coding assignments using the separate editing protocol. Expected answers, other cases, acceptance policy and scoring stay outside the workload. Each invocation gets a five-second limit, including process startup. Use synthetic data only. Executables can see each input when called, so refresh the held-out population when it stops being representative.

Three measures are built in. The context measure requires an exact result and scores serialized input bytes. Elapsed time requires an exact result and includes Docker startup. The distance measure takes coordinate pairs in `input`, requires each zero-based stop index exactly once, and independently sums the path from the origin and back. A missing stop fails the trial even if it shortens travel. Compare routes or drift by selecting `kind` and supplying the source ticket in `ticket`. A route preference applies to comparable future assignments only after other admission checks. Supply `kind` equal to `experiment` and an experiment ID in `experiment` to compare candidate algorithms under an existing objective grant. A failed baseline or missing instrument leaves the trial unavailable. Explicitly authorized imports of externally evaluated pairs remain available for other domains. Self-reported scores from a candidate are never consumed by the executable evaluator.

```sh
PYTHONPATH=tests python3 -m unittest -v test_economy.ProtectedTrials
```

The exercise runs an actual local optimizer, rejects a method that skips stops, applies a qualified routing decision to the next worker claim and removes a redundant instruction after the same executable handled a real edit. This establishes the mechanism on disposable local tools. It cannot predict a hosted model's behavior, judge unregistered task types or establish a business effect in a live cohort.

## Distributing a qualified routing improvement

The signed distribution path carries a short-lived preference between two existing tools. It transmits neither executable code nor a right to enroll profiles. Use it when installations have independently authorized the same implementations. The exporter hashes the image, executable arguments, provider, model and effort. Even fingerprints can identify tools. Restrict this path to generic, non-confidential methods and approved recipients. No transport runs automatically. Deliver the JSON envelope over an approved private channel.

1. A contributing installation may sign a generic `routing` proposal as described above. The recipient verifies it using contributor trust. This opens the investigation.
2. On the upstream evaluation installation, register a one-run `route` suite against that investigation ticket. Use the `distance` metric and independent synthetic holdouts. Run the suite. Supply the proposal ID, its expected revision and the resulting evaluation ID to `learning.approve`. Approval requires a positive independent verdict linked to the same ticket, an intact casebook, current evaluator and matching profile revisions. Imported measurements alone cannot qualify.
3. The upstream owner enables approved sharing and calls `learning.export` with the proposal and approved revision in `expected`. The returned signed document contains only the method fingerprints, purpose, schema, validity times, signer fingerprint and signature. A dedicated local Ed25519 key signs endorsements. Keep this identity separate from contributor, product and platform distribution keys.
4. Independently verify the public key returned by `learning.publisher`. At the receiving installation call `learning.pin` with that public key, `enabled:true` and `expected:0` on first enrollment. A contributor key is ineligible for this trust role. Receiving requires no outbound sharing grant.
5. Supply `learning.qualify` with `envelope`, a local ticket, locally eligible `baseline` and `candidate` aliases, and new held-out `cases`. This runs a fresh comparison before allowing any routing change. Inspect the qualification and its local evaluation. A neutral, harmful or unmeasured result leaves existing routes unchanged. A winner can affect comparable assignments only within the signed validity period and local authority. Providing the same envelope for that work class again retrieves the existing qualification. Revoke a pin by submitting the same public key with `enabled:false` and the current revision. Subsequent admissions ignore that endorsement, even if the key is later reenabled.

```sh
PYTHONPATH=tests python3 -m unittest -v test_economy.ProtectedTrials.test_distribution
```

The three-installation exercise checks duplicate delivery, missing approval, an untrusted publisher, tampering, a locally inconclusive comparison, a local win, actual route selection and revocation. This channel currently distributes route preferences for independently provisioned local methods. Ordinary platform packages follow their own update path.

### Historical design checks

For independently reproducible reports on static HTML, register surfaces in the project policy. For example, use `{"surfaces":{"navigation":{"aliases":["masthead"],"path":"app/index.html","selector":"header","property":"display","audience":"staff"}}}`. Supply the project, surface or alias, expected computed property value, theme, audience and first and current release IDs to learning.report. A preference also takes intent set to preference. Aliases are resolved under the current policy revision. An ambiguous alias or missing target cannot prove a defect. The operator is responsible for authorizing the inspection. The offline renderer reads the exact delivered HTML, disables script and requests, and checks both light and dark layouts. It cannot reproduce styles dependent on a separate stylesheet, scripts or live state. Use a protected browser scenario for those.
