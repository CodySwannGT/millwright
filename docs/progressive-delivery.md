# Limit exposure until checks and health agree

Choose this when a project can withdraw a release quickly. The first release has no healthy predecessor and runs all checks before exposure. Each later release keeps the previous target active until the new target passes both the post-deployment checks and a fresh health observation. Other projects retain their existing behavior.

## Enroll a project

1. Check the target, independent observer, recovery authority, scheduler and allowed limits with the client. A project policy is a record of the approved boundary. It cannot grant access to a receiver.
2. Include `millwright.progressive` in the project's `required` array. Preserve all other requirements. You can add the first independent observer while enrolling an existing remote target. Changing an existing observer or destination requires a new baseline. The name is reserved. Older controllers will see a missing executor. For an existing project, use the current revision with `project.policy`. A pending rollout or restoration prevents a policy switch.
3. Preview the [assurance policy](assurance.md). Supply the current assurance revision as `expected` or use zero for a new record. The example assumes an existing local check named `load`.

```json
{"schema":1,"op":"assurance.configure","args":{"project":"site","expected":0,"settings":{"tier":"standard","first_exposure_percent":3,"rollback_objective_seconds":120,"placement":{"load":{"mode":"post_deploy","severity":"low"}}}}}
```

Review the effective settings, obligations and open escapes. Submit the same request with the returned `approve` digest only within existing authority. A changed project policy requires a new preview and approval. Inspect `assurance.plan` for the proposed placement and `check.debt` for outstanding work. A hard-to-undo change, unknown impact, required checks and exhausted budgets keep their checks before exposure.

## Follow a release

- The signed manifest binds the predecessor, artifact, project policy, acceptance criteria, placement, execution choice, initial cohort, expiry interval and restoration objective. Millwright checks the predecessor before install. If it cannot verify the target, stop and reconcile.
- The gateway assigns each subject a stable bucket from 0 through 99. The policy bounds the number of eligible buckets. With small populations the observed proportion may differ. A pilot list further limits eligibility. A ticket requesting a canary uses at most 5 percent initially. A policy allowing 100 percent also starts at 5 percent so that the gate has a limited cohort.
- Each unpaused `tick` can run one check on the signed artifact. The owner can also call `check.post_deploy` with the release ID. Inspect the returned state and run evidence. A completed call returns the saved result. A concurrent call reports `busy`. An interrupted check can run again after its lease expires. The original isolation and case evidence rules apply. Checks should be safe to repeat.
- An authorized `release.observe` needs a **new** event after every post-deployment check has passed. A complete ordinary sample includes at least 100 observations, no duplicate effects, a healthy verdict, at most 2 percent errors and p95 at most 1,000 ms. Existing experiment and outcome gates still apply. Replaying an earlier event cannot widen the cohort. An incomplete local sample pauses the canary. An incomplete remote sample requests restoration. Exposure expires after `canary_seconds` (default 86,400).
- Failed or unavailable checks, duplicate effects, negative health, excessive errors or latency and expired canaries trigger restoration. A demonstrated failure after a pass of the same command on the immediate predecessor also opens an escape and tightens placement. An unavailable run provides no causal evidence. Periodic traces cannot discharge post-deployment checks.
- Inspect the release and incident records. A pending `restoring` record includes the start time, reason and objective. Once restoration is confirmed, `restoration` includes the confirmation time, elapsed seconds and whether the objective was met. An expired flag starts the clock at its deadline. An interrupted readback keeps the original start time. This measures controller detection through confirmed restoration. It cannot establish the first moment a customer was affected.

An unpaused scheduler handles expiration and resumes interrupted restoration even with autonomous dispatch off. The gateway stops selecting an expired canary without waiting for the scheduler. A remote receiver must enforce its own deadline. Loss of receiver access can prevent confirmation and must remain visible as unresolved recovery.

## Remote receiver contract

Require `remote_target.progressive` set to `true`, a deployment grant bound to the approved origin, and a separate `telemetry` source and credential. The observer uses the [signed telemetry protocol](delivery.md) including the actual cohort, event time and increasing sequence. Samples taken before the checks finished cannot promote. Remote experiments have no supported progressive receiver.

Use the existing signed deployment request protocol for each path. Sign successful readbacks in `X-Signature` with the deployment credential. The message is `RECEIPT`, the path and the lowercase SHA-256 hex digest of the exact response bytes, separated by newlines. Return the lowercase HMAC-SHA256 hex digest. Return HTTP 404 for an unknown resource. A PUT can return an empty successful response. The controller confirms effects by GET. Receivers must persist the effect identity, reject conflicting requests, enforce deadlines independently and apply changes only when the expected predecessor or canary is still current.

| Resource | Receiver obligation |
| --- | --- |
| `/canaries/<release>` | Accept the signed release envelope with `expires` in Unix seconds. Serve only the allowed cohort. Read back `release`, `artifact`, `healthy`, `previous`, `exposure` and `expires`. Stop canary service at expiry. |
| `/promotions/<effect>` | Accept `previous`, `release`, `artifact`, `expires` and `observation`. Check the current unexpired canary and predecessor atomically. Return those fields plus `effect` and `applied: true`. |
| `/releases/<release>` | Confirm the installed release, artifact and health. For a promoted release also attest `exposure: 100`. |
| `/rollbacks/<effect>` | Restore the specified artifact only from the expected release, or confirm the same automatic expiry has already restored it. Return `expected`, `active`, `artifact` and `applied: true`. The controller verifies the restored release separately. |

If the first attempt fails during a read before any promotion write, the controller records `not_sent`. Exposure stays limited. Resolve the cause and submit a fresh observation while the cohort is still eligible. Only the original process can establish that it never sent the write. The absence of a receipt on recovery cannot establish that.

After a lost install or promotion reply, inspect the pending release and call `release.reconcile` with its ID. Reconciliation reads the existing result without issuing another install or promotion. A missing, inconsistent or unauthenticated readback cannot advance the release. A confirmed canary install resumes observation. An expired canary requires withdrawal. A real receiver needs a separate conformance and recovery exercise before use.
