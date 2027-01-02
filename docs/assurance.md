# Choose how much confidence a release needs

Each client decides how much verification a change needs before users see it. Agents choose methods within that policy. A project without a policy runs every registered check before release, exactly as before.

The policy separates time to deploy from time to confidence. A deferred check creates a debt record. A periodic trace works through released source revisions. With [progressive delivery](progressive-delivery.md), a post-deployment check runs against the signed artifact while exposure is limited. Missing evidence never earns a pass.

## Tiers

The [readiness report](guardrails.md) recommends a tier with its reasons. Pick a tier, then override any field. Tiers are defaults, not rules.

| Tier | Worst severity allowed unverified | Deferral budget | Rollback objective | First exposure |
| --- | --- | --- | --- | --- |
| `prototype` | medium | 14 days or 50 deploys | 3600 s | 100% |
| `standard` (default) | low | 7 days or 20 deploys | 900 s | 25% |
| `regulated` | none | 0 days, 0 deploys | 300 s | 5% |

Every check blocks unless `placement` says otherwise. A placement is `{"mode":"periodic","severity":"low","cadence_seconds":86400}`. `severity` is the worst outcome if the check's failure reaches users. An omitted severity counts as high. The cadence defaults to one day and must be between 300 seconds and 30 days. A `regulated` project never defers, because its budget is zero.

Fields: `tier`, `max_unverified_severity` (none, low, medium, high), `rollback_objective_seconds`, `first_exposure_percent`, `obligations` (a list of text), `deferral` (`days`, `deploys`), `placement` (by check ID) and `classes` (name to globs).

## What always blocks

A check runs before release, and the plan records why, when any of these holds:

- The release matches a hard-to-undo class such as `migration`, `auth`, `payments`, `secrets`, `customer_sends` or `deletion`. The match covers everything the release ships, including earlier landings that were never released. Globs are lowercase and match lowercased `repo/path`. `*` crosses directories. A schema change since the active release also counts as a migration. Owners can add globs and classes. Built-in globs cannot be removed. Over-matching only makes a check block.
- A ticket's `risk` field names a class. Include the class even if the filename gives no hint, for example `payments` for an edit to `lib/view.py`. This includes owner-defined classes and tickets whose earlier edits survive in the same release. Names match as whole words, ignoring case. Spaces, underscores and punctuation, including nonbreaking hyphens, separate words. Built-in names also match singular and plural policy terms. `permissions`, `authentication` and `authorization` count as `auth`. `customer-facing sends` counts as `customer_sends`. Even a negated mention or a phrase split across a sentence boundary can require the check. General risk descriptions have no automatic mapping to these classes. A ticket can add requirements and cannot remove an existing one.
- The plan has no changed-path information, so the impact is unknown. Release requests of current heads fall in this group.
- The candidate changes more than one repository. Intermediate landings are never deployed, so a later failure could not be traced to them.
- The stored approval no longer matches the settings or the placed check's command.
- The check is listed in `required`, or bound by a review binding, a note contract, the ticket's acceptance or a surviving companion's acceptance.
- An obligation names the check. Matching ignores case and treats punctuation, including hyphens, as a separator. For example, `"PCI DSS 11.3: Load-test"` names `load`.
- The placement's severity is above `max_unverified_severity`.
- The deferral budget for that check is spent.
- The check has an unresolved escape, an escape ratchet covers the changed paths or class, or calibration is below the floor.

If every check would be deferred, the first check in `project.policy` order still blocks, with the reason `last_blocking_check`, even when another check would be cheaper or more relevant. A release never ships with no executed check. Configuration refuses a non-blocking placement that would break any of the policy rules above.

## Configure

The project stores tolerance in its own `assurance` record. For ordinary projects the assurance part of the proof key covers the settings digest and the blocking and deferred lists. Projects that require `millwright.progressive` also bind the rollout limits, approval and deferred commands to the release. Review the tolerance again after changing such a project's policy. Reasons are shown in the plan but are not keyed, so time passing, a new escape or another release's debt invalidates proof only when it moves a check. Resuming an installing release reuses the placement recorded in its manifest.

`assurance.configure` follows the same preview-then-approve pattern as `execution.configure`. Only the owner can configure it. Use the `assurance` record's revision as `expected`, starting at 0. A preview returns `scope`, `review` and `approve`. `review` lists escapes, ratchets, calibration and outstanding debt. Repeat the request with `approve` to store the policy. A project policy change after the preview returns `approval_changed`. A new escape returns `superseded`. Preview again in both cases. While any release of the project is installing, canary or paused, configuration returns `pending_release`. Retry after it finishes. `settings: null` removes the policy. Outstanding debt is still traced.

```json
{"schema":1,"op":"assurance.configure","args":{"project":"site","expected":0,"settings":{"tier":"standard","placement":{"load":{"mode":"periodic","severity":"low"}}}}}
```

`assurance.plan {project}` or `{ticket}` shows the effective tier, placement, debt and budget for each check, escapes, ratchets, calibration and any running trace. With a ticket, it also shows the changed paths, matched classes and decision reasons. `check.plan` returns `commands` (blocking) and `deferred`.

## Deferral budget and periodic runs

Each release that defers a check records a `deferral` when the release is created. The record holds the pins, ticket, ticket risk, matched classes and every path the release ships, so the debt survives activation by any version. A release that users saw stays in the debt even after a rollback. A release that never reached users does not count. A later blocking run can cover an outstanding deferral only if its verification records a pass for that check on identical source pins. A list of required checks alone provides no evidence of a pass.

The budget counts outstanding releases and the age of the oldest outstanding deferral, separately for each check. Once one more deferral would exceed `days` or `deploys`, the check blocks again.

Periodic work is a persisted trace that runs one check per step. The scheduler takes at most one step per tick. It handles exposure recovery and gives eligible work first use of the slot. A successful dispatch can still be followed by one due measurement. A pause or an active verification takes priority. A missing dispatch worker does not prevent independent periodic checks. `check.periodic {project, check?}` runs traces to completion. Each step renews a lease with a holder and an expiry immediately before its run. The lease lasts the policy's check timeout, capped at 300 seconds, plus 600 seconds for packaging and readback. Another holder gets `busy` until the lease expires. After a crash, the next holder resumes from the saved state. A check has at most one unfinished trace. The stored revision of a running trace includes the protocol version. On rollback, an older controller supersedes an unfamiliar trace without attributing a failure. The next check runs under the restored controller’s rules. A trace superseded by a project or release change leaves the check due again. The scheduler reads only running traces and projects with outstanding debt.

The first measurement uses the active release's deployed source pins. Landed changes that have yet to ship stay out of the comparison. A healthy current release may already contain the fix for a failure users experienced. Even if the active pins are unavailable, a pair of older releases can supply independent evidence. Unavailable pins stay unresolved.

On the first active failure, the trace tests the release the first deferral replaced and uses bisection to narrow the search. Bisection can skip versions and can cross a rollback or a release that ran every check. Only a measured pass verifies a deferred release. Skipped releases retain their debt.

On a pass, an unavailable result or a repeat failure on the same active release, the trace works through outstanding releases and exposed rollbacks. It starts in deployment order and rotates past unsuccessful comparisons, putting open incidents last. Each trace runs at most 12 measurements, including the active release and any predecessor. If a failure uses the last measurement, the next sweep gives that failure priority so its predecessor can fit. The saved position only determines the order. Each comparison needs fresh measurements. A healthy batch with work left reports `partial` and leaves the check due immediately.

Attribution requires a measured failure on a deferred release and a pass on its actual `previous` release in the same trace. The controller records an `escape` and opens a deduplicated incident ticket. The following outcomes open an incident without attributing an escape.

- `baseline_failing` means a predecessor also failed. Check the environment, command and consistency of the result.
- `inconclusive` means the evidence could not establish a passing predecessor or finish the historical check. Missing observations remain outstanding.
- `no_debt` means the failing release had no deferral for this check.

Each distinct failing transition on a check gets its own incident and ratchet. A repeat observation of the same release reuses the original incident and evidence. An approved clearance retires only the linked debt as `cleared` and preserves the observed failure. Historical rows already marked `verified` by an older controller are left intact. Use [check placement](check-placement.md) to distinguish direct observations from missing evidence.

A periodic run uses the current check definition on the release's source pins. It does not test the signed release artifact.

## Upgrades and rollback

Refresh an unapproved preview after changing controller versions. Existing settings remain in force. A change to the assurance implementation also changes the verification plan. Obtain fresh verification before relying on it.

Controllers through 1.40.41 that support deferral can ignore a class named only in a ticket's risk, even with settings saved on a newer controller. Keep sensitive work behind blocking checks on both versions before relying on rollback. On those older versions a manual check can keep reporting `running` after its previous holder's lease expires. Leave the scheduler enabled to take over. It supersedes an unfamiliar trace before starting fresh. Check `check.debt` and the individual measurements before counting any progress.

## Escape ratchet and calibration

Every escape adds an `assurance_ratchet` entry, so its paths and classes block for this client. A deferred change matched no hard-to-undo class when it was placed. The escape records the ticket's risk, the classes at placement and the classes under today's globs. An open escape also makes its check block everywhere in the project. Each open escape lowers calibration by 0.3 from 1.0. Below 0.5 (two open escapes), every non-blocking placement blocks. Only an approved `assurance.configure` with `clear` set to escape IDs clears an escape and its ratchet. Its preview lists them.

## Timing and scope

Use `mode: post_deploy` on a local check only after enrolling the project in [progressive delivery](progressive-delivery.md). The first release establishes a fully checked baseline. Later canaries can defer eligible checks to the period of limited exposure. A check that needs component comparisons, prior paths or the built-in product harness still runs before exposure. Remote checks, browser journeys and PRD conformance always block.

The owner sets live placements. Agents can [record a forecast before verification](check-placement.md) to measure the outcomes their choices would have missed. Forecasts cannot change the plan or release.
