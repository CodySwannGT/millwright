# Measure and improve a factory

Start with the outcome and work class the project has agreed to protect. On an existing project, run the following commands from the operator's environment.

```sh
millwright improvement next --project garden
millwright metrics status --project garden
millwright metrics catalog --project garden
millwright metrics query --project garden --metric verification.seconds --group-by policy
millwright metrics query --project garden --metric attempt.slot_seconds --group-by profile
millwright metrics score --project garden --window 86400
```

The local journal supplies the default measurements. An idle controller tick and each query advance a separate SQLite projection. The scheduler offers ordinary work first. No continuous exporter, model call, service, external read or hook is enabled by these commands. Existing workers of the same controller already share the journal.

Use the [project skill](../skills/millwright-metrics/SKILL.md) with the existing project-scoped MCP server. Its observation tools allow local reads and limit each page to ten rows. The operator CLI also supports installation diagnostics, sharing, provider receipts and trial administration. A read cannot change permissions, register a trial or start a job.

## Diagnose one observation

```sh
millwright metrics query --project garden --metric ci.job_seconds
millwright metrics explain --project garden --ref "$REF"
millwright metrics timeline '{"project":"garden","repository":"1234","run_id":"56","attempt":"1"}'
millwright metrics compare '{"project":"garden","metric":"ci.job_seconds","since":1796083200,"split":1796688000,"until":1797292800,"filters":{"runner":"opaque-pool"}}'
millwright metrics query --metric factory.pause_seconds --group-by reason
```

Replace the sample IDs, filters and times with observed values. All windows use inclusive start and exclusive end UTC seconds. Use `limit` up to 100 and the returned `next_offset` as `offset`. Pin the catalog's `definition` as `version` and fix both endpoints for repeatable comparisons. Query a narrower window if more than 10,000 rows match before filtering. Percentiles use nearest rank over observed values. Missing and zero are distinct. Group only on tags present in the observations.

| Question | Evidence and limits |
| --- | --- |
| Was the worker busy? | Compare creation, authorization, queue blocks, first start, checkpoint and restoration with slot occupancy. `metrics.intervals` takes one ticket, slot and stable episode `id` plus `wait`, `idle` and `reused` as arrays of UTC pairs. It unions overlapping waits and reports unattributed seconds. Supply disjoint observed slot states. |
| Did checks delay feedback? | [Collect Actions and review metadata](ci-baseline.md). Compare first failure, creation-to-start delay, total runner seconds, elapsed span and observed concurrency. Job overlap cannot establish dependency edges. A check inside a billed job is a breakdown of that job. |
| Did extra work protect the result? | Inspect verification inputs, control detection, quality adjudications, recurring trees, retries and delivery escapes. Check program versions, cache and policy before proposing reuse. |
| Was a person needed? | Run `metrics stops` without a project for declared emergencies per 100 starts and closed pause durations by cause. An unclassified stop withholds the rate. `pause --reason maintenance` distinguishes planned work. Classify unobserved causes as unknown. Separately record measured intervention minutes or rescues. |
| Did the method improve? | Compare eligible starts, open age, evidence coverage, occupied slot time, cash and escapes alongside [standing product outcomes](standing-outcomes.md). Follow [protected comparisons](improvement.md) to test alternatives and withdraw regressions. |

`metrics.explain` returns local associations. `metrics.compare` reports a difference in observed means only when both windows have coverage. Check cohort balance and independent evidence before attributing a change. The timeline exposes unknown dependency paths, idle capacity and cost. These require separate evidence.

## Define success before selecting work

`metrics.score` selects tickets by their first start in the window. Filter by `role`, `risk` or the observed `cohort`. Follow every attempt of those tickets through observation time. The denominator includes unsuccessful and retried attempts. A missing settlement, unfinished disposition or immature acceptance withholds the rate. The `window` is the required follow-up in seconds. Choose it before a comparison and keep it fixed.

The default `basis` of `verified` requires the controller's completed delivery with a matching release receipt and verification. A rollback, reopened completion or linked correction invalidates the earlier credit. For `review`, `production` or `product`, the owner must supply an independent `outcome.accepted` receipt for each disposition. Use the ticket, latest settled attempt, class and SHA-256 proof digest as tags, and 1 for accepted or 0 for rejected. The identity is the SHA-256 of compact JSON `["garden","ticket-id","review"]`. A new disposition revises the prior receipt. A missing review prevents scoring even if the checks passed. Cash per outcome only includes confirmed attempt charges when every attempt has a receipt.

For delivery performance, `metrics.deployment` requires a project, service, unique deployment, `environment` of `production`, `committed` and `deployed` UTC seconds, explicit `failed` and `rework` booleans and a proof digest. Include `incident` for a failure and `restored` once observed. To update the same rollout, include the next `revision`, `previous` proof digest and new proof. Query `service.deployment` for frequency per day in a bounded window, `service.lead_seconds` and `service.recovery_seconds` for elapsed times, and the means of `service.failed` and `service.rework` for rates. Require complete production coverage for the service. The source must establish the shipped commit, failure and restoration. Never substitute a preview or source archive.

## Receipts and costs

An authorized operator may import a minimized file with `millwright metrics record - < receipt.json`. Use one source per page, a stable `feed` per independent stream and `complete:false` during catch-up. An empty final page can close the same stream. The following sample uses placeholder values. Use an actual observation time within the detail window.

```json
{"project":"garden","source":"billing","feed":"host","complete":true,"events":[
  {"project":"garden","metric":"billing.total_usd","id":"statement-1","at":1797552000,
   "amount":2.1,"tags":{"provider":"build","period":"2026-12"}}
]}
```

Use `operator` for measured intervention or outcome evidence. Use the built-in reducers for GitHub and production. Never use free text, credentials, user identities, prompts or logs as IDs or labels. Upload at most 500 facts and 1 MiB. Identical observations are idempotent. Correct the same identity with the next positive `revision` and the previous sample's `hash` as `supersedes`. An unsupported identity, conflicting revision or reversed interval requires reconciliation.

Keep `billing.direct_usd`, `billing.allocated_usd` and `billing.unassigned_usd` apart from equivalent prices, forecasts, subscription quotas and time. `metrics.reconcile` matches one provider total per project and period. A balanced bill can still have unattributed charges. A repository total alone cannot establish a job cost.

For a dedicated host's closed billing period, `metrics.allocate` accepts `project`, `provider`, `period`, `host`, `proof`, `at`, `fixed_usd`, measured `capacity` and `idle` in slot-seconds, and `usage` mapping ticket IDs to occupied slot-seconds. It charges each ticket by its fraction of capacity. Idle and unexplained time remain unassigned. Use a single accounting authority for a shared host. Do not reallocate the same bill on several controllers. Shorter runs on a fixed bill can free capacity without reducing cash.

## Share only selected observations

Use file exchange between independent controllers only when authorized. Both sides must agree on a client, project identifier, definitions and exact metric list. Pin the public key and both instance IDs over an authenticated private channel. Keep the exchange within one client.

1. On each controller run `millwright metrics identity`. Save each `result` privately as `sender.json` and `receiver.json`. The public key verifies observations. Keep keys/observations.pem under the controller's separate signing-key custody. The standard encrypted backup excludes private keys. Restore the original key with owner-only permissions before resuming export. A missing or substituted key cannot silently replace the enrolled identity.
2. On the receiver, create the expected participant. On the sender, approve the matching export. Use the current revision in `expected` when editing an existing policy.

```sh
jq '. + {project:"garden",source:"factory",expected:0,metrics:["ci.job_seconds"]}' sender.json | millwright metrics trust -
jq '{project:"garden",recipient:.producer,expected:0,metrics:["ci.job_seconds"]}' receiver.json | millwright metrics share -
```

3. Run `millwright metrics export --project garden --recipient "$DEST"` on the sender. Transfer its `result` as `page.json` over an approved private transport. The signature authenticates content. Transport and storage must protect confidentiality.
4. Run `jq '{project:"garden",envelope:.}' page.json | millwright metrics import -` on the receiver. Pass the returned `ack` as `--ack` on the next export. Pages delayed beyond retention acknowledge expired rows as missing and leave coverage incomplete until a fresh page arrives. Without that acknowledgment the sender repeats the current page. Continue until coverage is complete. Investigate an incomplete upstream feed before requesting more empty pages.
5. Query `millwright metrics query --project garden --scope client --metric ci.job_seconds`. The receiver deduplicates provider events across observers. Independent executions keep distinct identities. Conflicts are excluded. Missing or stale participants leave a gap. Use `enabled:false` with project, peer field and expected revision on both grants to stop sharing. Retain required audit records.

No ticket claims, execution grants or evidence files cross this interface. Share a provider feed from one authority where possible. Cross-controller statistics require a common eligibility policy. To score across controllers, explicitly enroll the full `score_metrics` list from the project catalog on each side. Use `metrics score --scope client` with the same window, basis and work class. The receiver combines numerators and occupied seconds across independent histories. A missing or stale scoring feed withholds the rate. Each issue still needs a single claim authority. A CI observer is a separate [signed source](ci-baseline.md), never a second factory.

## Readiness and recovery

Declare a [mission need](readiness.md) such as `{"kind":"measurement","id":"ci.job_seconds","scope":"client","freshness":86400,"min_sample":20}` only for an objective that needs joint coverage. A single installation may use `local`. Pin the exact remote controller IDs with `producers`, the expected `unit` and matching tags with `filters` when the mission depends on them. Readiness uses a scoped query, sample floor, freshness and source gaps. Experiment permission is separate.

`metrics.status` reports journal progress, local feeds, CPU spent projecting pages and database size. `metrics.scan` advances one page. Repeat while catching up. A pass processes up to 500 events and 500 facts. Detail lasts up to 30 days. Storage pressure can shorten that interval. Check the reported detail floor and truncation flag before selecting a comparison window. `metrics.history` returns compact local totals for expired detail up to 90 days. A later correction can invalidate a compact bucket. Replaying from the journal can recover invalid totals when the affected detail fits in the cache. Otherwise treat them as unavailable. Historical percentiles require detail.

The database reserves about 30 MiB plus its rollback journal. Low free space or contention can pause collection. Restore the protected controller journal, signing keys and artifacts together. With the controller stopped, move aside only `observations.sqlite` and its journal to rebuild from committed receipts. Never delete controller records to repair a report. Monitor artifact, backup and transfer growth separately before enabling recurring external reads.

`metrics.otlp` accepts the same metric, project and time window and returns OpenTelemetry JSON under `result`. It exports counts and, for complete windows, mean and p95 gauges. There are no project or sample labels. Use an authorized collector for transport. Keep exact identities, corrections and accounting in the ledger.

### Independent outcomes

Use [signed evidence pages](feedback.md#observe-independent-releases-and-paired-decisions)
to trace delivery and recovery across isolated builds. Inspect `release.verified`,
`release.recovered` and `release.human_assisted`. Unknown attribution stays missing.
Group `decision.caught`, `decision.unsafe`, `decision.wrong_hold` and
`decision.deferred` by role within one trial and method. These are fractions.
Caught and unsafe use defective cases, wrong holds use valid cases and deferrals
use all cases. Keep the case counts. Only the independent summary distinguishes
the trust and freshness of each source from its historical observations.
Upgrade sharing peers to the same catalog definition before exchanging factory
pages. Allow the rebuildable metrics index to catch up with `metrics scan`.

Two installations can observe the same work or test case. Within client scope,
identical independent observations count once, even from different observers.
A release credited to two work items or a case with conflicting truth labels
cannot establish a result. If their proofs or results differ,
the comparison omits the disputed observation and reports a conflict. The
controller retains local ticket authority. A shared fraction cannot establish
a local delivery.
