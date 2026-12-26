# Choose how much confidence a release needs

Each client decides how much verification a change needs before users see it. Agents choose methods within that policy. A project without a policy runs every registered check before release, exactly as before.

The policy separates time to deploy from time to confidence. A check can move off the release path. It is never skipped. A deferred check runs later against what was actually deployed. A failure is traced to the release that caused it and opens an incident ticket.

## Tiers

Pick a tier, then override any field. Tiers are defaults, not rules.

| Tier | Worst severity allowed unverified | Deferral budget | Rollback objective | First exposure |
| --- | --- | --- | --- | --- |
| `prototype` | medium | 14 days or 50 deploys | 3600 s | 100% |
| `standard` (default) | low | 7 days or 20 deploys | 900 s | 25% |
| `regulated` | none | 0 days, 0 deploys | 300 s | 5% |

Every check blocks unless `placement` says otherwise. A placement is `{"mode":"periodic","severity":"low","cadence_seconds":86400}`. `severity` is the worst outcome if the check's failure reaches users. An omitted severity counts as high. The cadence defaults to one day and must be between 300 seconds and 30 days. A `regulated` project never defers, because its budget is zero.

Fields: `tier`, `max_unverified_severity` (none, low, medium, high), `rollback_objective_seconds`, `first_exposure_percent`, `obligations` (a list of text), `deferral` (`days`, `deploys`), `placement` (by check ID) and `classes` (name to globs).

## What always blocks

A check runs before release, and the plan records why, when any of these holds:

- The change matches a hard-to-undo class: `migration`, `auth`, `payments`, `secrets`, `customer_sends` or `deletion`. Globs match `repo/path` in lowercase, and `*` crosses directories. A schema change since the active release also counts as a migration. Owners can add globs and classes. Built-in globs cannot be removed.
- The plan has no changed-path information, so the impact is unknown. Release requests of current heads fall in this group.
- The stored approval no longer matches the settings or the placed check's command.
- The check is bound by a review binding, a note contract, the ticket's acceptance or a surviving companion's acceptance.
- An obligation names the check as a whole word, for example `"PCI DSS 11.3: pentest"`.
- The placement's severity is above `max_unverified_severity`.
- The deferral budget for that check is spent.
- An escape ratchet covers the changed paths or class.
- Calibration is below the floor.

Configuration refuses a non-blocking placement that would break any of the policy rules above.

## Configure

`assurance.configure` follows the same preview-then-approve pattern as `execution.configure`. Only the owner can configure it. A preview returns `scope`, `review` and `approve`. Repeat the request with `approve` to store the policy. Use the project revision as `expected`. A new escape recorded after the preview returns `superseded`. Preview again. Configuration is refused while a deployment or canary is pending, because the canary's readback compares the whole policy digest. `settings: null` removes the policy.

```json
{"schema":1,"op":"assurance.configure","args":{"project":"site","expected":7,"settings":{"tier":"standard","placement":{"load":{"mode":"periodic","severity":"low"}}}}}
```

`project.policy` refuses an `assurance` field with `use_assurance_configure` and keeps the stored value. Changing a placed check's command through `project.policy` invalidates the approval, so every check blocks until an owner approves again.

`assurance.plan {project}` or `{ticket}` shows the effective tier, placement, debt and budget for each check, ratchets and calibration. With a ticket, it also shows its changed paths, matched classes and the decision with reasons. `check.plan` returns `commands` (blocking) and `deferred`.

## Deferral budget and periodic runs

Each release that defers a check records a `deferral` with the release, pins, ticket, ticket risk, matched classes and changed paths. The record is written when the release is created, so it survives activation by any version. Releases that never reach users are not debt. A later release that passed the check before exposure clears the debt behind it.

The budget counts outstanding releases and the age of the oldest outstanding deferral, separately for each check. Once one more deferral would exceed `days` or `deploys`, the check blocks again.

The scheduler runs at most one due check per tick, on its cadence. Use `check.periodic {project, check?}` to run one now, and `check.debt {project}` to list the records. A periodic run uses the active release's deployed pins, never the mirror heads, so landed but undeployed work is not blamed. A pass clears the debt up to the active release. A failure is bisected across the deferred releases to the first failing one, in at most 12 runs. Releases before it are marked verified. The run records an `escape` and opens one deduplicated incident ticket for that project, check and release.

## Escape ratchet and calibration

If the escaping change was judged routine or low risk, or matched no hard-to-undo class, its paths and classes become blocking for this client through an `assurance_ratchet` entry. Each unresolved ratchet lowers the project's calibration by 0.3 from 1.0. Below 0.5 (two unresolved escapes), every non-blocking placement blocks. Only an approved `assurance.configure` with `clear` set to ratchet IDs clears them. Its preview lists the escapes behind them.

## Not built yet

- `post_deploy` placement is accepted by validation but refused by `assurance.configure` with `post_deploy_requires_progressive_delivery` until progressive delivery lands (issue #124).
- `rollback_objective_seconds` and `first_exposure_percent` are recorded but not enforced until #124.
- Agent-chosen placement, scored against escapes, is issue #125. Today only the owner places checks.
- Remote checks, browser journeys and PRD conformance always block.
