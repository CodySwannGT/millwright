# Work, agents and connectors

## Control boundary

Use one independently administered, non-root account on each controller. Everyone with a shell as this account is an owner. Do not give workers that shell. Use an SSH alias with verified host keys and a forced `millwright worker-rpc` command with forwarding, PTY and user startup files disabled for delegated tokens. Full operator SSH uses `millwright --host ALIAS status`. Start the private service with `serve`. The CLI runs the same single operation directly when the socket is absent. Use the same private absolute MW_HOME in both contexts and keep the path short enough for a Unix socket. Local defaults use ~/.millwright.

Run `setup --guided` and press Enter after each answer. A blank line accepts the displayed default. If input ends before both lines are complete, the CLI returns `incomplete_setup` before creating a local installation or contacting a remote controller. Retry the prompts or pass a JSON file with `setup --config FILE`. The initial configuration sets the label, local slots and cost policy once. Use `configure` and `cost.policy` for later changes.

`millwright rpc` takes one schema-1 JSON object on stdin. Send op, args, request and the expected instance UUID in target. A restricted caller also supplies token in that private stream. CLI groups accept either spaces or dots. Send a literal dash for JSON argument input from stdin. Do not put credentials into CLI arguments. Use --pretty for formatted output. A 16 MiB request limit applies. Exit 0 means an accepted operation, 1 indicates rejection and 2 a transport or parsing problem. Inspect result.state, passed, complete and any discrepancies before relying on an outcome.

```json
{"schema":1,"request":"desk-704","target":"REPLACE_WITH_UUID","op":"ticket.hold","args":{"ticket":"VISIT-12","expected":1,"hold":true}}
```

Use a new request ID per action. Without one the controller generates it. Reuse an ID only for an identical retry. A recorded response is historical. For interrupted multi-step operations, inspect status, history and relevant effect IDs before continuing. The local SQLite WAL is the single writer. Schema 1 is in engine/schema.sql. The record projection uses kind, ID and revision. Transition details include the actor, timestamp, request, controlling instance and event chain. The chain detects corruption against trusted checkpoints. It cannot protect against a malicious controller administrator. Keep exported records private, including IDs, diffs and internal evidence links. Backups require independent custody.

## Starting and governing work

* Create the example or adopt one or more explicit directories with `project adopt '{"id":"portal","repos":{"ui":"/private/ui","api":"/private/api"},"branch":"main","policy":{"checks":[]}}'`. This records private bare mirrors of committed history. Do not point it at a client without authorization. Unavailable components block dispatch. Recheck with project.refresh. To [add a repository later](operator.md#add-a-repository-to-a-project-that-is-already-here), use project.extend. The installer never runs application install hooks. Missing protected checks block verification.
* Inspect the adopted revision with `project inventory '{"project":"portal","repo":"api","kind":"schemas"}'`. Use `dependencies`, `automation` or `documentation` for the other groups and `offset` to page. The inventory covers recognizable committed files and skips protected paths. It cannot resolve every runtime import. Compare hashes after refresh.
* Use ontology.index, ontology.search, ontology.impact and ontology.validate. Define terms and scoped aliases with ontology.put. Preserve competing observations with claim.record. The index and wiki can lag the underlying authority. Review unresolved links and customer-facing clients flagged for version control checks. Maintain explicit decision dependencies for consequential changes. The index does not infer a complete dependency graph.
* If review requires another attempt, the controller owner can use `ticket.revise` with the current revision and `changes` of `{"max_attempts":5}` to allow five attempts in total. Choose a whole number from 1 through 12 at least as large as the count already used. This applies to inactive, unfinished implementation tickets and excludes release requests. The limit alone preserves authorization, holds, checkpoints and charged usage. Check the remaining budget before resuming.
* For [ticket refinement](ticket-refinement.md), take a project and a useful title at intake. Before execution, bind every acceptance criterion to project evidence, bound the scope and verify authority. The owner can approve one ticket, or [let tickets start by themselves](ticket-start.md) within limits. The system supplies local recovery and budget defaults. A proposal or quote cannot authorize work. Use prd.put and prd.coverage for versioned larger commitments, ticket.submit with parent, requirements, exclusions and dependencies for their decomposition. A closed tracker issue does not establish that the required Git objects landed. Semantic exclusions use shared conflicts and rule IDs. No decision depends on chat memory.
* Review `explain --ticket ID` to check admission against current reservations and funding. An explanation never holds a slot. Decline an unstarted proposal with `ticket.reject`, its expected revision and a reason. Page through `ticket.timeline` using the returned `next` as `after`. Follow the evidence references in the protected records. Recheck dependent work after revising a PRD or decision.
* Use decision.ask with scope, rule, audience, tickets, fields, question, alternatives in options, evidence and recommendation. Answer against the exact question ID and expected revision. Record a later authoritative change using decision.revise against the rule revision or a new bound question. The owner must be in the decision audience to answer directly. An argv element of the form `{"decision":"notice","field":"hours"}` in a protected check resolves to a JSON scalar argument. Never pass a decision as executable shell text.
* Submit instructions to the native client through the ticket. The agent receives a scoped brief, pins and optional guidance. The agent_mandate field comes from the first section of the installed AGENTS.md. It explains how the Bitter Lesson guides method choice and how [delegated ownership](agent-first.md#delegated-ownership) assigns decisions within human-defined limits. The mandate grants no capabilities. Ticket instructions and learned guidance stay separate. New products inherit that section in AGENTS.md and import it from CLAUDE.md. Adopted repositories keep their files intact and still receive the mandate with every new assignment. Run with `run --ticket ID`. For manual inspection use --until planning, commit, verify or land. Continue with the current attempt fence in the private request field args.continue. Use claim for a manual lease and git.prepare to materialize it. Read check.plan before executing. An owner may change protected settings through project.policy with expected revision. That invalidates previous authority.
* Use suspend with the attempt, fence and a wait object containing project, repo, run, commit, number and check. Supply nonblank strings for project, repo, commit and check. Use a positive integer for number. A run ID may be a nonblank string or a positive integer. Preserve its type on replay. Boolean and floating-point values are invalid. The commit must match the candidate or anchored workspace base. Reconcile callbacks that arrive before registration against the provider. callback adds result to the same fields. Do not submit callbacks from an unauthenticated external message. A checkpoint contains a file manifest, bases and digest. A changed file on both sides requires reconciliation. No VM snapshot is required. An ambiguous launch stays blocked. A fresh attempt must verify its own candidate.
* Pause stops admissions while status and recovery remain available. The daemon checks work every five seconds between cycles. Simultaneous manual and worker requests share capacity reservations. Reconcile with recover. Work that was cut off [goes on by itself](ticket-start.md#when-work-ends-too-early). Otherwise inspect the ticket, workspace, evidence and cause before ticket.revise. Revoked, expired and mismatched leases fail. A policy revision does not reverse a past customer action.

For inspection only, access.grant writes a private file for an actor, ticket, attempt, requested actions and expiry up to one day. Preview requires a specific running environment. The token is never a shell login. Use access.revoke to invalidate it. Preview URLs are short-lived read-only loopback views. For remote viewing use approved local SSH forwarding to the single reported loopback port on a trusted operator account with that forwarding permission. Do not enable general forwarding on restricted accounts. shell.clone is an owner-only diagnostic copy. Never execute inherited code from it outside isolation.

## Coding profiles

Set `routing` at setup, through `configure`, in project policy or on a ticket. The hard limits `subscription-only`, `api-only` and `local-only` all apply together. A conflict blocks dispatch. Local profiles are the offline worker and external executables with networking disabled. Subscription profiles use dedicated native login volumes. An agent that costs money for each run also needs [something that ends the run in time](#agents-that-cost-money-for-each-run).

The most specific preference wins among eligible alternatives. Choose `subscription-preferred`, `fastest`, `highest-quality` or `lowest-cost` to rank by funding type or the enrolled estimates. Set `concurrency` on a profile to limit simultaneous reservations. Only list profiles the assignment can actually use. On quota exhaustion the controller keeps a validated draft if the worker returned one. The profile rests, and the ticket goes on with another candidate or [waits until the limit resets](ticket-start.md#when-an-agent-reaches-its-limit). That uses up no attempt. A native `resume` also requires `resume_attempt` from the same profile revision and ticket.

Native and external images require /bin/sh, cp, mkdir and tar. The controller supplies a read-only seed. The client receives a disposable copy in /tmp/work and a shared byte allowance for that copy, temporary files and output. A separately managed account volume needs its own limit. The controller validates ordinary files and scope before copying changes back. An interrupted launch can lose edits that never reached the controller. Run `recover` and reconcile an uncertain attempt before retrying.

Use profile.inspect for installed client discovery. The portable worker image must contain the actual client executable on PATH and accept arbitrary commands. Use a distribution pinned by digest with the dedicated identity's home mounted at /tmp/home. The mounted volume, if used, is solely for that login. Use [millwright login](operator.md#sign-in-to-coding-agents) or provision it through the official sign-in flow with the container user matching the controller's numeric UID and GID. Never mount the operator's home, a Docker socket or a production secret. The native model network must be an administrator-controlled egress-restricted Docker network. A network name alone cannot enforce an allowlist. Approve the actual project, account, data access and unattended use separately.

```json
{"id":"private-client","provider":"codex","model":"MODEL","authorized":true,"image":"repository@sha256:REPLACE","network":"restricted","volume":"dedicated-login","expires":0,"projects":["synthetic"],"roles":["implementation"],"timeout":300,"quota":1}
```

Replace placeholders and expiry before enrollment. The example is expired deliberately. The same fields support claude. Use profile.probe only after authorization. It checks native login status in the selected image. Do not reuse a resume ID outside the authorized assignment. Check requested versus observed settings in the attempt. Unconfirmed mandatory values are refused. The supervisor classifies expiry, quota and malformed output without buying an alternative. Use profiles in priority consideration only when all alternatives are authorized. Native adapters follow [Codex exec](https://developers.openai.com/codex/noninteractive/) and [Claude print mode](https://code.claude.com/docs/en/cli-reference). Model or account permission is not inferred from an installed binary.

For an explicitly authorized non-billable native check on a dedicated test account use `python3 scripts/conformance.py --profile /private/profile.json --dedicated-test-account`. It asks the native client to write a single notice on synthetic source. No native model test is part of normal acceptance.

An external profile uses provider external, a pinned image and argv. It runs in /tmp/work on source copies with JSON on stdin. Read work, role, constraints, bases, intent, instructions and guidance. Edit files and print one object such as `{"outcome":"edited","model":"local","usage":{"input":90,"output":5}}`. Optional fields include effort and session. No model, usage or cost is deduced from success. The trusted offline executable consumes an edits list with one item per attempt, either a bundled patch name or a mapping from repo to unified diff. An empty list permits a checkpointed draft to continue. It exercises orchestration, not language understanding.

### Agents that cost money for each run

An agent with a key costs money for each run. It gets work only if something ends a run once it has cost `enforced_cash`. The number in the profile alone ends nothing.

| Agent | What ends its run at `enforced_cash` | Enrolling it with `metered` |
| --- | --- | --- |
| `claude` | Its own program. The factory passes the amount on as `--max-budget-usd` | possible |
| `codex` | Nothing. It knows no limit in money | refused |
| `external` | Nothing that the factory knows of | refused |

- **A run can still cost a little more.** Claude's program [compares after each answer](https://code.claude.com/docs/en/agent-sdk/agent-loop#budget-headroom), and with an estimate of its own. So the last answer can go past the amount, and the bill can differ. Set `enforced_cash` lower than what you would accept.
- **Set a limit at the provider as well,** and note in `hard_cap_reference` where it is. This is a note for people. The factory only checks that there is one, and it ends nothing.
- Such a profile needs a `credential` for inference, `metered` true, `enforced_cash`, `hard_cap_reference` and no `volume`. The factory, the project and the ticket each need a cash limit that covers it. All of them start at zero. The factory books the whole amount for each run until it knows what the run has cost.

`profile.put` refuses every other agent with `metered`. The reason is `unbounded_meter`, and the answer says what to do instead.

**A factory that has such an agent from an earlier version** gives it no new work. Its tickets go to another agent that may do them. If there is none, or if a ticket names only this one, the ticket waits with `agent_uncapped`. The same goes for one that names this agent and others that are turned off. That uses up no attempt, and the ticket goes on by itself once it has an agent. Work that had begun is finished, and a finished change still moves onto what others landed meanwhile, because no agent starts for that. That books no money either, for any agent. Only if one has to work on it after all, its amount is booked, and without enough money left the ticket stops with `budget_exhausted`. `health`, `start.show` and the preview of `start.set` name these agents under `no_spend_cap`, each with what to do. That is no alert, because the factory is well and keeps updating itself. Give the agent a subscription login, or turn it off:

```sh
millwright profile enable --id AGENT --enabled false
```

`profile.enable` changes only that. To change anything else, `profile.put` needs the whole profile again.

A version before this one starts such an agent again, without a limit. If you go back to one, turn the agent off first. It stays off there.

**The factory only knows what a profile says.** Without `metered`, an agent counts as one that costs nothing extra. So sign in with a subscription and not with a key, in the volume here and on [another machine](other-machines.md#set-up-a-machine). Nothing counts or ends what a key costs there. The same goes for a [worker that pulls its tickets](ops.md#worker-enrollment): it brings its own agent, and the factory does not see what that costs.

## Transport recipes

Use integrations.plan and integrations.discover, then integrations.configure with consent true after checking scope. Grant a separate credential with action integration:ROUTE and/or signing reference with action intake:ROUTE through credential.grant. Use exact HTTPS origins, service-specific tokens and least privilege. HTTP is limited to 127.0.0.1 for testing. Never put keys in origins. Polling interval is in seconds and must be at least ten. Disable owned registrations with integrations.remove and revoke grants. Provider-side webhook setup remains with the administrator. Use integrations.status and integrations.test to detect a missing connection.

| Source | Configuration and supported protocol |
|---|---|
| [GitHub](https://docs.github.com/en/rest/issues/issues) | API origin, owner/repo target. Bearer token. Paginated issues, issue creation, PRs, reviews, checks, deployment registration and Actions dispatch by named action. Actions require explicit zero-charge and nonproduction controls. |
| [Linear](https://linear.app/developers/graphql) | API origin, team UUID, GraphQL team issue pagination and creation. Use auth raw for a personal access key. |
| [Jira](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-search/) | Site origin, project key, search/jql and issue creation. Use auth basic for an approved encoded test identity or a scoped OAuth origin. |
| [Slack](https://docs.slack.dev/reference/methods/chat.postMessage/), [Teams](https://learn.microsoft.com/en-us/graph/api/channel-post-messages?view=graph-rest-1.0) and [Telegram](https://core.telegram.org/bots/api) | Origins https://slack.com, https://graph.microsoft.com/v1.0 and https://api.telegram.org. Supply target workspace or team, channel, and members mapping external user IDs to internal actors. Grant chat and notify separately. Telegram uses the Bot API token in the outbound request path. Do not log that path. |

Hosted mode requires hosted true and sync authority. A project may have several hosted issue lists, and a ticket waits only for its own ([how it works](factory-github.md#choose-the-primary-queues)). integrations.sync reads the full page set. A missing or malformed page withholds eligibility. A tracker must supply an issue list and usable states. Linear must explicitly say whether another page follows. Each continuation cursor must be a new nonempty string. If any page fails, the last complete queue stays intact until the next successful sync. Tracker title, priority and closed state have one source. Runtime acceptance, holds and leases stay local. Existing issue sync routes should use creator tracker with the matching external ID ROUTE/NUMBER. Use creator evidence for secondary diagnostic paths. Signals from different routes are separate incidents, even when their provider identifiers match (a GitHub deployment is identified by its repository and deployment, so routes that watch one repository share its incident); send the same stable `group` from each route to correlate them. A group never matches a bare provider identifier, and a shared incident recovers only when every alert that reported it has recovered (a route's GitHub deployments count as one alert, so a later successful deployment ends an earlier failed one; a status orders only within its own deployment). An incident opened before 1.40.24 is not continued by later signals, because its record cannot show how it was grouped; close it once its sources have recovered. A delivery failure after an uncertain remote write leaves an effect. Reconcile issue creation by marker with effects.reconcile. Other ambiguous actions are held. Never retry under a new key without checking the actual recipient.

Use git.connect for an authorized local bare remote outside the factory or an HTTPS repository with a matching Git grant URL and action git:ID. Configure actions fetch and/or publish, project, repo and zero_charge. git.fetch permits only fast-forward changes. git.publish checks the proof and branch expectation and reads the pushed ref back. Give a separate route for PR creation. The operator must establish that remote pushes cannot trigger unintended paid jobs. Test first with a local bare receiver. From then on the project lives there: a ticket that runs by itself [waits until its change has been sent and merged there](ticket-start.md#when-the-project-lives-in-a-repository-elsewhere). To pause, repeat git.connect without `publish`, or set the GitHub App up without it: the project still lives there, and finished changes wait. `git disconnect --id ID --expected REVISION` ends the connection. Then the project lives only in the factory, and what waited lands here by itself. git.connect, or an App with `fetch` or `publish`, connects it again.

### Inbound relay

The relay is a trust boundary. Validate provider-specific signatures and workspace membership there. Map only approved events. Use separate project routes and independent secrets. Send `signals.accept` or `chat.receive` through private RPC with route, envelope and signature. The envelope fields are instance, project, route, unique id, at (Unix seconds) and payload. Sign sorted compact ASCII JSON (Python json.dumps with sort_keys=True and separators comma and colon) with HMAC-SHA256 in lowercase hex. For outbound polling provide GET /events?after=N returning events, an array of these signed objects with consecutive sequence fields inside each envelope. Authorize relay and set interval. A gap stops cursor advancement. Poison event metadata is retained by digest. Repair the mapping at source and replay under a new delivery ID. The controller never needs a public administrative listener.

| Observation source | Required fields from the approved provider delivery |
|---|---|
| [CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Acting_Alarm_Changes.html) | EventBridge detail.alarmName, detail.state.value |
| [Datadog](https://docs.datadoghq.com/integrations/webhooks/) | Template alert_id and transition using the alert identity and transition variables |
| [New Relic](https://docs.newrelic.com/docs/alerts/get-notified/destinations/) | Workflow webhook issueId and state |
| [Dynatrace](https://docs.dynatrace.com/docs/analyze-explore-automate/workflows/default-workflow-actions/http-request-workflow-action) | Workflow HTTP request with problemId and status |
| [Sentry](https://docs.sentry.io/organization/integrations/integration-platform/webhooks/issues/) | data.issue.id and action |
| [PostHog](https://posthog.com/docs/data-pipelines/destinations/webhook) | Event name as event. Clicks are observations only. |
| [GitHub](https://docs.github.com/en/webhooks/webhook-events-and-payloads) | repository.full_name, check_run or workflow_run with id, head_sha and conclusion, or deployment_status.id, deployment_status.state and deployment.id. Relay attaches release for containment. |
| Local structured | subject, state and optional service, environment, group, metric, value, trace, candidate, commit, fault, release |

For [deployment status deliveries](https://docs.github.com/en/webhooks/webhook-events-and-payloads#deployment_status), use the deployment's own state even when an associated check reports another result. Status IDs identify individual observations. The repository and deployment ID tie those observations to one incident within the same project, environment, service and release. Supply a shared group only for intentionally correlated events. With no deployment ID the controller can track the individual status but cannot infer a recovery across statuses. The controller preserves historical receipts.

Within one repository and deployment, compare `deployment_status.created_at` in UTC when both observations have a valid, timezone-aware creation time. Use positive integer status IDs to break ties or when a creation time is missing. This is an ordering convention for a single deployment. Supply the provider time when possible. With no comparable source fields or across different deployments in a shared group, use the event envelope time and favor a failure on an exact tie. A late status still counts as a receipt and cannot trigger containment.

For chat bind user, channel and op to the signed envelope. Operations are status, research, submit, draft and answer. Only answer with a specific question ID, expected revision and structured answer. Status omits private evidence. The daemon posts pending decision questions only to a wholly authorized membership list. Thread IDs are optional. Caller-supplied names alone grant no authorization. Tests in tests/test_signals.py show signed inputs and controlled receiver requests. The tests do not establish provider-side permission or delivery.

A direct decision notification checks the question again after reserving delivery. A concurrent answer or revision returns a `superseded` effect with reason `question_changed` and no transport receipt. A current, revised question can be notified separately. A lost reply after handoff remains uncertain. Do not resend an uncertain effect.

## Consultation and digest

For a bounded second opinion, enroll an approved native or external profile with explicit roles ["foreman"] and a project restriction. Call foreman with consult (the question), project, tickets (up to 20 IDs in this project), profile and optional budget. The consultation runs as an attributed, budgeted ticket. The process receives the scoped brief and queue facts and an empty brief directory. It writes brief/advice.json containing recommendation (one listed ID or null), summary and uncertainty. The controller accepts no other file changes. Advice grants no authority. Use foreman with assign, expected and advice (the advice record ID) for a separately fenced claim. Changed input ticket revisions invalidate the recommendation. Routine queue inspection and scheduling need no consultation.

On an autonomous installation, the next scheduler tick follows the latest current recommendation for each project within the compared work and incident class. All unrelated tickets retain their queue positions. The scheduler skips ineligible work and checks the lease, scope, budget, policy and holds independently. Changing a compared ticket or reconfiguring or pausing the controller invalidates the preference. A consultation in manual mode has no automatic effect.

## Revised work and evidence

A changed tracker description clears local authorization. The controller stores its digest and keeps the last reviewed acceptance criteria until reconciliation. After a PRD changes, include the current `prd_revision` and the ticket's `expected` revision in `ticket.revise`, with corrected scope, requirements and the intended authorization in `changes`. Stale children cannot satisfy coverage. Reservations compare the paths that two patterns can match, including files that have yet to be created. If comparison exceeds its work budget, narrow the patterns.

Changes to a pending decision's wording, options, recommendation or supporting evidence invalidate earlier replies. A future decision takes effect at its scheduled time. Until then, the prior effective answer governs. A withdrawal removes the answer from work briefs.

Check failures and infrastructure outages hold a candidate independently. A matching recovery clears only its own cause. Chat routes need both `chat` and `evidence` to request a ticket's verification summary. The reply contains identifiers and verdicts. Raw evidence stays with the controller.

For consented chat routes with notify permission set preference to decisions, digest or off. Digest delivery uses the configured thread, a daily UTC snapshot of project state counts and up to ten pending question IDs visible to every mapped member. Keep the membership list synchronized with the real channel. Channel access and distribution authority must be checked before enabling a route. A new route revision starts a new snapshot. The ticket remains available through the CLI during an outage. An ambiguous send stays uncertain until reconciled.

## Public GitHub and private Beads

GitHub routes with `sync` use the same [issue ownership settings](factory-github.md#choose-the-work) as the GitHub App. New connections inherit the project's default. Add `"issue_ownership":"shared"` to filter by the `millwright` label or supply a custom `label`. Preview and apply changes using the existing route ID and its current `expected` revision. Sync again after a change.

A project with a public GitHub tracker can use an anonymous read-only connection. Start with a private installation and an adopted project. Replace the project and target below for other repositories. Inspect the proposed route before applying it. Never reuse a route ID for another target.

```sh
route='{"project":"millwright","id":"github","provider":"github","origin":"https://api.github.com","auth":"public","target":"CodySwannGT/millwright","hosted":true,"actions":["sync"],"creator":"tracker","consent":true}'
millwright integrations plan "$route"
millwright integrations configure "$route"
millwright integrations sync --id github
```

This mode only reads the selected repository's issue list. It sends no token and has no comment, issue creation or repository write capability. A failed or stale read blocks dispatch. Account for GitHub rate limits and pagination. An imported request needs scope, acceptance and independent authorization. Send the route and issue number in the external field of signed chat submissions, for example `github/42`. The sender must create or select a hosted issue first. Tracker-owned alerts with this key can arrive before the issue. The next successful import reconciles the pending link. Avoid duplicate creators and never match titles alone.

With the optional Beads CLI (tested with 1.3.1), use a new private path outside every checkout and worker mount. Keep the same MW_HOME as the configured controller. The command reads GitHub via Millwright once and populates a private embedded Dolt database.

```sh
python3 -B "$prefix/current/scripts/beads.py" --project millwright --graph "$HOME/millwright-work"
python3 -B "$prefix/current/scripts/check_beads.py"
```

Rerun the first command to refresh. Beads creates its own private metadata. Use the same directory as HOME and working directory when inspecting with `bd --sandbox list --all`. Keep these files private and back up separately. Do not configure a push remote. Deferred reference epics use the GitHub URL as their identity and a managed title and description. Put private planning in child tasks. The tool leaves children intact through closure and reopening. Keep dispatch, holds, verification and release decisions in Millwright. Treat issue text as untrusted. This integration grants no access to Slack and sends nothing back to GitHub.

## Backups during active work

Use the [backup and recovery instructions](ops.md) to confirm the latest encrypted export and its off-host receipt. A healthy controller alone cannot establish backup freshness. Check scheduler health throughout a large export and retain the last verified recovery point until readback succeeds.

## Recovering knowledge and connector state

This controller can search and restore both plain source indexes and independently compressed revisions. Installing it keeps existing data and new index writes in the plain format. When reading a packed revision it checks the artifact digest, the declared decompression limit, the digest of the original rows and the source references. Recovery also checks retained packed revisions before moving files or transferring writer authority. Each revision stands alone.

A home that already uses packed indexes requires database reader 4 and backup format 5. Keep a tested controller with that capability for rollback. Rebuilding an index with a compatible controller can write a new plain revision, but it leaves earlier revisions in place and preserves the minimum reader. If a restore rejects the index, retain the original home and try a verified recovery point with a compatible controller. Never edit the database version or discard historical artifacts to force a restore.

Run `millwright ontology rebuild --project NAME` after losing a derived index or wiki. It checks journal integrity, regenerates the source index from pinned Git heads and restores missing pages. If the entire private wiki is absent, it reconstructs all projects in that installation because they share a history. A surviving wiki keeps existing drafts. The operation refuses an untracked, nonempty wiki root. Claim search results report agreement with the currently effective decision for that scope. A claim cannot override intent.

Check the machine-readable category, independently of the local display label. The Linear adapter understands `triage`, `backlog`, `unstarted`, `started`, `completed` and `canceled`. Jira uses `new`, `indeterminate` and `done`. An unknown category, including Jira `undefined`, makes the snapshot incomplete with `unsupported_tracker_state`. Keep the earlier issues and resolve the mapping before dispatch. A complete, understood snapshot restores normal eligibility checks.

Use a fresh connector ID for a different project, provider, destination, channel or authority. This keeps receipts and cursors bound to their origin. Tracker snapshots commit only after every page and revision passes validation. Disabling a hosted route immediately suspends admission through it. A signed relay can redeliver a committed sequence with the same fingerprint. A sequence conflict, a gap or bad signature stops progress at the previous receipt. Inspect `list --kind relay_receipt` for quarantined authenticated events. Correct rejected payloads at the source using a fresh ID and sequence. Receipts retain the reason and fingerprint without copying message content.

See [independent checkout replay](replay.md) for portable verification and cohort follow-up.

## Returning edits from a restricted worker

If a native client cannot create its nested sandbox, set `response_edits: true` on a Codex or Claude profile. Keep the existing container and network restrictions. Millwright supplies the existing UTF-8 files in ticket scope, up to 128 KiB in total. The worker returns a JSON list of exact replacements. Millwright rejects direct workspace changes, ambiguous matches, unknown paths and empty edits. Staging, scope, budget, private-input checks and independent verification still apply. This mode cannot add, rename or delete files. Limit the ticket to the text the worker needs. The normal checkout remains mounted as for ordinary native clients.
