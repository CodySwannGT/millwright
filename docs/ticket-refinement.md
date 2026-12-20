# From a request to a verified change

People and integrations can file a rough request. The agent owns refinement. A title and project suffice for intake. Before claiming work, determine who benefits, what would change, what must stay true and how the factory can tell. Use the smallest independent observation that could disprove the outcome.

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

## Choose evidence

* For behavior, map each acceptance string to a nonempty array of applicable check IDs, e.g. `{"Customer can decline":["checkout-decline","orders"]}`. A criterion equal to a registered check ID can use that ID directly. A check limited to another scope cannot satisfy the request. Register executable checks through trusted project policy. Ticket input cannot install commands.
* For exact source facts use a repository-relative `path` including the repository name and one of `equals`, `contains`, `sha256` or `exists: true`. Paths must be in scope. Private omitted inputs cannot serve as evidence. Use `exists` only when existence is the outcome. The verifier reads pinned bytes before the candidate runs.
* A matching case in the current protected PRD suite can cover a PRD criterion. Deferred children stay integrated until the combined journey passes. Project-required bindings and exclusions still apply. A ticket cannot weaken them.
* Controller-managed work uses its own evidence, such as protected comparison results, signed release readback or migration checks. Changing a ticket's source or role cannot confer that authority.

`ticket.refine` reports zero-based criterion indexes, unresolved reasons, available checks and any prior failure. The project-scoped MCP tool `ticket_refinement` reads the same inspection with just a ticket ID. Use the controller for previews and revisions. A preview cannot grant access.

## Delivery and upgrades

Inspect `check.show` for the candidate. Each run records `review.criteria` and any `review.companions`. A failed file assertion yields `acceptance_mismatch`. Read the failure index and operator, repair the implementation and verify again. The next agent brief carries a bounded failure summary without the expected bytes. A later ticket must preserve the evidence of every surviving contribution to the same release.

Older open tickets need a current binding before their next attempt. For a deferred pre-upgrade landing, attach `verification` to its unchanged criteria with `ticket.revise`. The combined candidate must earn fresh evidence. An existing canary without an acceptance fingerprint requires rollback and reverification before a new promotion. Completed history remains intact.

When the tracker changes the request or closes it, inspect the new source. Explicitly resubmit the relevant acceptance and verification with the current revision before restoring execution authority. Reauthorizing alone cannot make stale evidence current.
