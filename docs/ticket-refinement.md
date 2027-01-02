# From a request to a verified change

People and integrations can file a rough request. The agent owns refinement. A title and project suffice for intake. Before claiming work, determine who benefits, what would change, what must stay true and how the factory can tell. Use the smallest independent observation that could disprove the outcome.

## Hand off work to a fresh agent

Use `ticket.refine` to read the two stages together. A rough request gets an automatic `initial_investigation` at intake. That snapshot can age. Read the current report again before editing or claiming the ticket.

* **Investigation.** When `investigation.ready` is true, a fresh agent can review the listed project records. The controller supplies a question to investigate, a read scope, a budget, the expected deliverable and any proposed fields. This local pass uses zero provider calls and opens no worker lease. It can run before anyone has approved implementation. Report what happened, the evidence for it, what should change and a check that would fail if the change were wrong. Leave disputed facts open. A model consultation or an external investigation still needs its own authority.
* **Implementation.** Read `implementation.blockers`, the outcome in `value`, scope, dependencies, instructions, decisions, risk, exclusions, recovery, budget and evidence plan. The readiness result uses the local worker's live admission preview, including spending and capacity controls. A preview with `changes` describes the proposed revision. Only a successful claim reserves work. Claim checks current conditions again and freezes the evidence and decision revisions in the worker brief.

### From an alert to a proposal

Reporters can provide a short title or send a supported signal. For example, a monitoring adapter can supply a service, environment, metric, trace ID, release and normalized severity. Millwright correlates reports from one route, or from several routes that send the same `group`, and surfaces up to eight signal references, including the decisive observation for a new episode. It uses service and metric names to search the project index. A tracker-owned signal becomes available when its scoped issue link resolves. Raw descriptions and commands from a webhook stay out of the brief.

For a tracker issue with linked reports, read `investigation.linked`. Its `visible` count describes the citations in this brief. When `more` is true, there are additional reports for this issue. The controller checks the current project mappings against the full set of confirmed links. It keeps the latest report and cites evidence for conflicting outcomes even when newer duplicates would otherwise fill the brief. One report can support two conflicting mappings.

A `mapping` of `unique` means the matching rules point to one outcome. Some reports may still have no match. A value of `unmapped` means no rule matched. With `conflict`, read the cited reports and resolve the disagreement before proposing changes. The controller supplies no proposal in this case. A new policy can change the result on the next read, including for reports linked by an earlier version.

For an advisory feed, use the generic signal adapter with the CVE identifier as the entire `subject` and an actionable state such as `open`. The brief retains a well-formed identifier. The reporter supplies a lead. Applicability to the project's actual dependencies still requires evidence.

For a signal-generated incident, a file check can accidentally hide the requested wording from the worker. For example, “show Saturday hours” does not tell the agent which hours to publish. If a `contains`, `lacks` or `equals` assertion requires literal text, put the approved text in the matching criterion, value, instructions or a governing answer. A quoted JSON string also works for text containing line breaks. The controller never copies expected bytes out of an assertion that a person wrote. `missing_outcome_input` blocks implementation and `implementation.missing_inputs` gives the zero-based criterion indexes. Leave an unknown schedule open for investigation. For private examples or results the agent should derive independently, use a registered behavior check. Literal presence alone cannot establish that the wording is correct.

If a project already knows the desired behavior, its owner can add a mapping under `review` in the project policy. This example assumes a registered check named `weekend-hours` with `compare_paths` containing `site/guide.txt`.

```json
{
  "bindings": {"Visitors see accurate weekend hours": ["weekend-hours"]},
  "signals": [{
    "match": {"route": "sentry", "service": "guide", "environment": "live", "metric": "weekends"},
    "outcome": "Visitors see accurate weekend hours"
  }]
}
```

The match requires an exact route and service. Environment and metric are optional. A unique match can suggest a missing outcome, acceptance criterion and paths in `investigation.proposal`. An exact title matching a protected criterion or an explicit file content assertion can also supply a starting point. Conflicting outcomes leave the proposal empty. Compare paths describe inputs to a test and may cover only part of a fix. Review any suggested scope, dependencies and governing decisions. Preview the changes and use the current ticket revision for `ticket.revise`. Suggestions carry no approval.

For an automatically created incident, replace the generated investigation title as the outcome by supplying a concrete `value`. Unless the owner lets [every ticket start](ticket-start.md#alerts), an episode that recovers or reopens during work invalidates the previous authorization. Reconcile the new evidence and explicitly supply the relevant acceptance and verification again. A late observation cannot reverse a newer state.

## A small change

Assume a registered project named `clinic` has a repository named `app`. Capture the request with no execution permission.

```sh
millwright ticket submit '{"id":"COPY-8","project":"clinic","title":"Make the heading say Home comfort appointment"}'
millwright ticket refine '{"ticket":"COPY-8"}'
```

Read the original source, applicable decisions, matching code and previous failures. Check `decision_revisions`, `references` and `counterexamples` against the current project. Look up governed facts with `intent.inspect`. Respect exclusions and dependencies. Resolve ordinary details within delegated discretion. Ask only when an unresolved decision would materially affect the result, risk or authority.

Preview a proposed change without writing a revision, opening a worker slot or approving execution.

```sh
proposal='{"scope":["app/index.html"],"acceptance":["The appointment heading identifies home comfort visits"],"verification":{"The appointment heading identifies home comfort visits":{"path":"app/index.html","contains":"<h1>Home comfort appointment</h1>"}}}'
millwright ticket refine "{\"ticket\":\"COPY-8\",\"changes\":$proposal}"
```

For this static source contract a literal check is sufficient. If the request concerns what people see, prefer a registered browser journey that observes the rendered heading. A string inside a comment could pass a source check. Confirm that the verifier would fail on a plausible wrong implementation.

Apply the reviewed change against the revision returned by `ticket.refine`. The example assumes the first revision is still current. If it changed, inspect the new request first.

```sh
millwright ticket revise "{\"ticket\":\"COPY-8\",\"expected\":1,\"changes\":$proposal}"
millwright explain --ticket COPY-8
```

`authorization` should still be present here. Only enable work within the delegated boundary. `explain` checks live admission including budget and capacity. An authorized draft with `["looks good"]` alone remains blocked by `unverified_acceptance`. The controller checks the evidence plan again before work, on resume and at delivery.

## Resume after an external check

After an external wait, read `checkpoint` in the ticket context or the worker's `context.json`. It identifies the saved tree and any candidate that preceded the draft. The controller checks the last assignment and the saved file list before showing it. Restore separately checks the files it uses.

* `prior_check`, when present, describes a receipt for the exact waiting commit and attempt number. A successful result can predate uncommitted changes. The draft still requires its own verification.
* `intent_changed` flags a change to the ticket version or governing revisions. Work from the current decisions, scope, budget and repository state.
* `earlier_failure` references a failed candidate and verification run from the brief before the wait. It is historical. Current feedback remains in `prior_failure`. A missing or damaged earlier brief can leave `prior_context_unavailable` without preventing recovery of an intact draft.

These references convey no permission. Missing references give no evidence of success. The previous lease, protected commands, raw check names and old briefing stay with the controller.

## Choose evidence

* For behavior, map each acceptance string to a nonempty array of applicable check IDs, e.g. `{"Customer can decline":["checkout-decline","orders"]}`. A criterion equal to a registered check ID can use that ID directly. A check limited to another scope cannot satisfy the request. Register executable checks through trusted project policy. Ticket input cannot install commands.
* For exact source facts use a repository-relative `path` including the repository name and one of `equals`, `contains`, `lacks` or `sha256`. `lacks` holds once the text is no longer in the file, and the file still has to be there. Use it for what is removed or replaced. It also holds when everything around the text was deleted, so pair it with a `contains` in the same file: the new text, or something next to it that has to stay. Paths must be in scope. Private omitted inputs cannot serve as evidence. An `exists: true` assertion can supplement a project check bound to that same criterion. On its own it returns `presence_only` and blocks the claim.
* For implementation tickets with file assertions, read `matched_before` alongside `matched` in the verification receipt. If all file assertions already passed on the pinned base, the ticket needs a linked example that failed before and passed afterward. Otherwise it returns to repair with `acceptance_unchanged`. A changed string proves only the stated file fact. For behavior, choose a check that actually exercises it.
* A matching case in the current protected PRD suite can cover a PRD criterion. Deferred children stay integrated until the combined journey passes. Project-required bindings and exclusions still apply. A ticket cannot weaken them.
* Controller-managed work uses its own evidence, such as protected comparison results, signed release readback or migration checks. Changing a ticket's source or role cannot confer that authority.

`ticket.refine` reports zero-based criterion indexes, unresolved reasons, available checks and any prior failure. The project-scoped MCP tool `ticket_refinement` accepts a ticket ID and an optional baseline. Use the controller for previews and revisions. A preview cannot grant access.

## Which example ran?

`coverage: "check"` records a binding to a check. A successful build alone tells you little about whether a customer received a discount. To require specific observations, pick names from `available_cases` under the relevant check. For example, suppose the protected project policy includes this entry in `checks`.

```json
{
  "id": "offer",
  "cwd": "site",
  "argv": ["python3", "-c", "from offers import eligible\nreport_case('at-threshold', eligible(10))\nreport_case('above-threshold', eligible(11))"],
  "cases": ["at-threshold", "above-threshold"],
  "compare_paths": ["site/offers.py"]
}
```

The registered Python program can call `report_case(name, condition)` with an observed Boolean. Read into a variable first and compare that: `page = open('hours.html').read()`, then `report_case('open on Saturday', 'Saturday' in page)`. A call that opens the file itself ends with an error. Each result has a unique name. A false result fails the check and lets the remaining examples run. An exception can make the evidence inconclusive. Ordinary assertion and print checks retain check-level coverage. A printed label alone cannot meet an explicit case requirement. Registered Python unittest checks also supply case results. Prefer a full test ID whenever a short name could match more than one method.

The ticket can now supply this `verification` value.

```json
{
  "An order qualifies from ten items onward": {
    "check": "offer",
    "cases": ["at-threshold", "above-threshold"]
  }
}
```

`coverage: "case"` describes what the ticket requires. Admission checks the names and scope. Verification requires each linked case to pass on the candidate, along with every applicable policy obligation. A repeated name, two aliases for one result, a skipped example or the same name under a different check cannot fill a gap. Inspect `evidence.criteria` for observations. Missing or stale evidence and revision previews return `evidence: null`.

## Did this example catch the defect?

Use an existing `check.baseline` ID for the candidate's base or an earlier verification run ID for the same ticket, intent and base. To measure an unmeasured base, the owner can run `millwright check baseline --project garden` before changing it. This runs the project's local checks. The comparison itself reads existing receipts and schedules no work.

```sh
millwright ticket refine --ticket OFFER-8 --baseline "$BASELINE_ID"
```

| Field | How to use it |
|---|---|
| `state` | Read the named example's own outcome alongside the enclosing run and any missing requirements. |
| `regression: fail_to_pass` | The example rejected the earlier behavior and passed on the verified candidate. |
| `regression: pass_to_pass` | It passed on both versions. It may still guard against another defect. |
| `regression: unknown` | Inspect `reason`. Missing observations, mismatched inputs, a still-failing run or a reused result cannot establish a fresh repair. Cached observations identify the original run in `reused_from`. |
| `mutation` | A separate fault control can show whether the case noticed a deliberate perturbation. `unknown` means there is no usable control result. |

`compare_paths` opts a protected check into source comparisons. List exact repository-prefixed implementation paths that may change. Both arms receive the same source boundary, excluding generated release history and injected assets. Millwright pins the other files, command, policy, verifier, runtime and case inventory. At least one implementation input must differ. Changed unittest sources, skipped tests and infrastructure failures cannot establish a repair. Checks without this option keep their usual inputs.

The scope is the named examples. A fix that accepts only ten items passes the boundary example and fails at eleven. Use the evidence to choose a discriminating follow-up when it matters. A comparison can never authorize execution or delivery. See the [blinded trials](improvement.md#what-did-case-evidence-change).

## Distinguish a change from a preserved fact

For an implementation with file assertions, at least one assertion must become true or a named example must move from failure to success. If the guide already says “Weekends closed”, the assertion that it contains “Weekends” proves no change. A green check that preserves the appointment notice cannot establish that the guide now shows opening hours.

For a behavior change with an unchanged file guard, register a protected check with `compare_paths`, measure the base with `check.baseline` and link the relevant cases in the ticket. The latest measurement for the project must match the controller, project revision, policy and actual base. The proof pins its ID. Candidate verification needs a fresh result with the same test and comparable inputs. A failure in an unlinked example supplies no credit. Review the qualifying `change` in the criterion receipt. Unchanged companion tickets still establish preservation only.

Use `must_change: true` on a file assertion or a named case binding when that criterion must show a new result of its own. For example, changing the contact number must not get credit for fixing Saturday bookings. Split intended changes from preserved behavior, even when they share a check.

```json
{
  "acceptance": ["Accept Saturday bookings", "Keep Sunday closed", "Show the new phone number"],
  "verification": {
    "Accept Saturday bookings": {"check":"appointments","cases":["opens","last_minute"],"must_change":true},
    "Keep Sunday closed": {"check":"appointments","cases":["sunday"]},
    "Show the new phone number": {"path":"site/contact.txt","contains":"555-0123","must_change":true}
  }
}
```

* The owner measures a protected check with `check.baseline` before assigning a named change. Include every implementation input that may vary in `compare_paths`. Keep tests and independent reference data fixed. Missing comparison support returns `comparison_required`. An absent or stale baseline blocks assignment with `change_baseline_required`. If the named failures are unconfirmed, inspect `change_not_reproduced` before revising the claim.
* Every marked case must fail on the pinned base and pass in a comparable fresh run. The controller runs the marked check again even if a component result exists. Read the baseline, check and list of cases in `change`. Keep a separate protected check for the instant bookings must stop. A first and a last available minute alone cannot establish the closing boundary or every minute between them.
* A marked file assertion must be false on the original source and true on both the authored source and the final candidate. A different new fact cannot substitute for the requested one. A later ticket carrying forward the contribution must preserve it without repeating the change. Omit the flag on preservation. The only accepted value is the JSON boolean `true`. An existing-source release cannot request this flag.

Resolve authorization, scope, holds, dependencies and available capacity before interpreting a change precondition. For an otherwise eligible ticket, the controller uses the project mirrors at the current branch revisions. It checks marked examples against the latest measurement at those revisions and reads the marked files from the same Git objects. Uncommitted changes in the operator's checkout have no effect.

* `change_already_matched` means a marked file assertion is true already. Preview a more precise assertion with `ticket.refine`. If the request is to keep the current value while fixing another problem, keep that assertion and omit its change flag.
* A missing file can be the reason to implement a feature. `change_source_unavailable` means the controller could not establish the base. Restore access to the tracked revisions or resolve the source policy problem before retrying. A private input or a preserved asset cannot serve as a file assertion.

No work is reserved for these holds. Repeat the readiness check after a new commit. The original comparison still runs when verifying the candidate because the project can advance between a claim and checkout.

If verification reports `acceptance_unchanged`, inspect `matched_before` and any per-criterion `change_problem`. Strengthen the assertion to cover the requested effect, or measure the real failing behavior and link it. Repeat verification with fresh checks if a cached result prevented comparison.

An owner can use `release.request` to publish existing, explicitly pinned sources. Custom assertions on that request must still match the approved source and the candidate artifact. The controller checks the pins and requires no source edit.

## Delivery and upgrades

Inspect `check.show` for the candidate. Each run records `review.criteria` and any `review.companions`. A failed file assertion yields `acceptance_mismatch`. Read the failure index and operator, repair the implementation and verify again. The next agent brief carries a bounded failure summary without the expected bytes. Only texts that an agent wrote when it [got the ticket ready](ticket-start.md) are in the brief, under `looked_for`, because that agent saw no more than the worker does. A later ticket must preserve the evidence of every surviving contribution to the same release.

Older open tickets need a current binding before their next attempt. For a deferred pre-upgrade landing, attach `verification` to its unchanged criteria with `ticket.revise`. The combined candidate must earn fresh evidence. An existing canary without an acceptance fingerprint requires rollback and reverification before a new promotion. Completed history remains intact.

An older version does not know `lacks`. Put open tickets that use it on hold [before you go back](ticket-start.md#before-you-go-back-to-an-older-version).

For an open ticket with a standalone presence assertion, supply a content check or an independent project binding. A deferred contribution with a frozen acceptance fingerprint needs the project binding. Check that scoped paths name an actual project repository. The controller refuses a scope that includes a nonexistent repository before reserving work.

When the tracker changes the request or closes it, inspect the new source. Explicitly resubmit the relevant acceptance and verification with the current revision before restoring execution authority. Reauthorizing alone cannot make stale evidence current.
