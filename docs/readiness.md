# What can this factory do today?

A project may be able to ship fixes while it has no way to tell whether those fixes improve customer satisfaction. Check the mission you care about. An empty human queue only means there are no identified decisions or access requests.

```sh
millwright mission portfolio
millwright mission portfolio --owner agent
millwright mission status --project garden
```

Add `--guardrails` to `mission status` for [what the project has covered and how that is known](guardrails.md), including testing, review, leaked credentials, security, load and recovery. The extra report does not change mission readiness.

These owner queries read current controller records. Each check reports a state, reason, evidence, who acts next and what to do. Shared gaps list affected missions. The [project-scoped MCP tool and skill](../skills/millwright-readiness/SKILL.md) omit mission titles and underlying evidence. They cannot change a mission, read another project or open work.

The owner status includes `environment` even when no mission requires it. Use `environment.plan` to see the available starting conditions. A supported plan stays unproven until the controller checks the actual candidate and the verified revision lands. A missing capability or failed setup blocks that proof. `mission.scan` can propose work for the gap without authorizing it. An explicit opt-out reports a restriction. A successful check can still miss a dependency the project has never declared.

## Declare a mission

For example, separate measuring a booking outcome from authorizing experiments to improve it. Run these commands against an enrolled project with your own IDs.

```sh
millwright mission.set '{"project":"garden","id":"measure","title":"Measure completed bookings","needs":[{"kind":"objective","id":"booking"}]}'
millwright mission.set '{"project":"garden","id":"improve","title":"Improve booking completion","needs":[{"kind":"experiment","id":"booking"},{"kind":"delivery"}]}'
millwright mission status --project garden --id improve
millwright mission scan --project garden
```

Use the same definitions without `project` in the optional `missions` array on `project.create` or `project.adopt`. On a new product plan the events, measurement checks and baseline alongside the feature. On an inherited product inventory existing queries, permissions, coverage and costs first. Reuse trustworthy evidence. If you have a measure but no access to the underlying source, include the specific integration or protected check that would establish it.

Until a project declares a mission, status shows local or selected tracker intake and delivery. It also surfaces pending decisions and existing unreferenced objectives automatically. A project with no stated outcome gets a discovery task for the agent. Once somebody has answered `running.outcome` in the guardrail report, status says the same as that answer: that the owner can [pick one of the proposed measures](guardrails.md#would-we-know-if-a-change-made-things-better), that none is needed, or that the project measures it itself. Inferred IDs start with `auto-`. A declared mission enables periodic scans. A [standing objective](standing-outcomes.md) on its own enrolls only its outcome checks. Include all the capabilities your mission needs. A local project can operate without a hosted tracker, chat or autonomous dispatch.

## Choose evidence

| Need | Evidence and limits |
| --- | --- |
| `capability` with operation `id`, `environment` and optional `expect` | [Bind scoped evidence](capabilities.md) from a gateway, brokered read, integration action or protected check. Use `restricted` to identify an intentional boundary. |
| `embedded` | Compare [guidance and skills](embedded.md#review-upgrades-through-the-factory) at the indexed Git heads with the installed platform. Review each repository separately. Host trust and discovery require separate confirmation. |
| `path` with operation `id` and `environment` | [Source to ticket](feedback.md#prove-a-path) on the selected hosted tracker. Requires a signed observation, control results, a complete sync and the matching imported ticket. |
| `proxy` with proxy objective `id` and distinct `outcome` | [Compare populations and gains](feedback.md#challenge-a-product-measure) for two standing objectives. |
| `feedback` with measure `id` and `sample` | [Coverage](feedback.md#monitor-coverage) of forecasts, receipts or handoffs on recent implementation tickets. |
| `intake` | Local submission or a recent complete read from the selected tracker. The administrator controls which systems can submit to it. |
| `integration` with route `id` and optional `action` | Consent, grants and receipts for the selected action or each configured action. Receipts must follow configuration changes and be at most five minutes old. A quiet route may need a fresh observation. |
| `worker` with `id` | Enrollment, generation and qualification within a day. Remote liveness needs separate confirmation. Dispatch rechecks the runtime. |
| `automation` | Operator permission, holds, local qualification and recent scheduler activity. Omit this for manual operation. |
| `environment` | [Verified starting state](delivery.md#verify-the-starting-state) for the current integrated revision. Delivery missions include this check when a fixture, PRD journey, browser product or explicit mode calls for it. |
| `delivery` | Check configuration, scoped external grants and an active signed deployment with a receipt matching current pins and policy within a day. Use `release.readback` to verify the active target and refresh its one-day observation. |
| `check` with check `id` | A passed review of the named protected check on the current project heads, policy and decision pins. Use a real check for a capability specific to the product. |
| `guardrail` with area `id` | [Recorded answers](guardrails.md) for one area, such as `secrets` or `shipping`. `covered` and `not_needed` are ready, `missing` is blocked. Checks whether the need is met, never which tool meets it. |
| `effort` with `id` and `sample`, or `instrumentation` with event `id`, `route` and `metric` | [Observed outcomes](feedback.md) from enough efforts, or from a named source and metric. |
| `decision` with rule `id` | Effective governing answer. A pending question points to its authorized answer channel. |
| `objective` with objective `id` | Current revision, eligibility, exposure, denominator, sample, freshness, attribution window, baseline comparison, guardrails and stop conditions. |
| `measurement` with metric `id` | A [scoped observation](metrics.md) with `min_sample` (default 1), `freshness` in seconds (default 86400) and `scope` of `local` or `client`. The latter requires enrolled participants with current, complete receipts. |
| `experiment` with objective `id` | Measurement plus bounded authority, trial limits, stop rules and any current treatment. A measured gain and authorization for wider adoption are separate decisions. |
| `factory` | Project history in this controller. Inspect verified deliveries, median lead time, escapes, cost coverage, verification controls, compute, retries and measured improvements. Human intervention counts cover self-reported `decision.answer` responses with `respondent_kind` set to `human` or `agent`. Unknown respondents are counted separately. |

`ready` means the requested checks have evidence. `blocked` identifies a specific obstacle. `unknown` means the capability has yet to be established. `partial` covers mixed, incomplete or stale evidence. A blocker takes precedence. A `restricted` row is excluded from the aggregate unless all rows are restricted. Successful access across that boundary is a blocker. Readiness never grants authority or blocks unrelated work. It does not contact providers, read credential contents or rerun verification. A ready cumulative measurement may still show a missed target. Standing objectives report a missed target as blocked. Missing prices and missing comparisons yield unknown rates.

A restored factory retains deployment history. The backup does not contain running targets. An activation or successful readback from before the latest restore cannot establish current delivery, even at the same filesystem path. The delivery check reports `delivery_stale` with no current observation until the active target is verified or a new activation succeeds. Status never contacts or installs a target.

When delivery evidence expires, run `millwright release readback --release RELEASE_ID` as the owner with a new request ID. A successful live check of the matching deployment renews readiness without redeploying. Replaying a saved response leaves the observation time unchanged. A failed check blocks readiness until a fresh check succeeds. Changed pins, policy or grants still require revalidation.

For the booking example, use [objective.set and objective.record](economy.md) with a real source, eligible cohort, denominator and correction events. Check `learning.status` for coverage before the first trial. If conversion is measurable but exposure lacks authority, measuring can be ready while improving is blocked. Agents own instrumentation and repairs. Ask a human only for missing intent, access, consent or limits. Use established credential channels.

## Reconcile and verify

`mission.scan` opens private, unapproved, empty-scope proposals for agent gaps. An unpaused controller tick revisits at most one due enrolled project, with a five-minute interval per project. No external ticket or message is sent. Use the existing ticket to refine scope and verify a fix within delegated authority. Rescanning the same gap keeps its ticket, even if declined. When the evidence changes, status updates on the next read. Reconciliation cancels untouched obsolete proposals and preserves edited or claimed work. A recurrence can open a fresh proposal.

Replace the complete declaration using `mission.set` with its current `expected` revision. To stop monitoring, use `millwright mission.retire '{"project":"garden","id":"improve","expected":1}'`. Retiring the last declaration stops full mission scans. Any standing objectives keep their own checks. Evidence remains available. Use the returned revision to reactivate that ID.

Millwright's own self-development run saves `mission.json` beside its private build evidence when the installed controller supports it. Each isolated authority sees only its own history. Do not interpret missing history as zero cost or a successful improvement.
